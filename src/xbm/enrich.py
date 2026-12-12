"""Enrichment: linked-page extraction, image reading, and categorization with
Claude, one call per bookmark.

Failure policy
- Per-item problems (dead link, odd image, model hiccup) -> retry later with
  exponential backoff, give up after N attempts. The bookmark stays fully
  searchable on its raw text either way.
- Account-level problems (bad key, no credit, unknown model) -> abort the run
  so the job fails loudly and the dead-man's switch fires.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import sqlite3
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlsplit

import anthropic
import httpx
import trafilatura

from . import safefetch
from .config import Settings
from .db import tx, utcnow
from .store import reindex_fts

log = logging.getLogger("xbm.enrich")

ENRICH_VERSION = 1
CONTENT_TYPES = [
    "paper", "tool_or_repo", "product", "article", "thread_or_opinion", "news", "tutorial",
    "dataset", "job", "event", "video", "announcement", "meme_or_humor", "other",
]
_ARXIV = re.compile(r"arxiv\.org/(?:abs|pdf|html)/([0-9]{4}\.[0-9]{4,5}|[a-z\-]+/[0-9]{7})", re.IGNORECASE)
_YT = re.compile(r"(?:youtube\.com|youtu\.be)", re.IGNORECASE)


class FatalEnrichError(RuntimeError):
    pass


@dataclass
class Item:
    pk: int
    id: str
    author: str | None
    text: str
    quoted_text: str | None
    quoted_author: str | None
    urls: list[dict]
    media: list[dict]
    attempts: int


def _tool_schema(categories: list[str]) -> dict:
    return {
        "name": "record_bookmark",
        "description": "Record the analysis of one saved X/Twitter post.",
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "1-2 plain sentences: what this is and the key point/claim/finding. Concrete nouns, numbers, names."},
                "categories": {"type": "array", "items": {"type": "string", "enum": categories}, "minItems": 1, "maxItems": 3},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "4-10 lowercase search keywords incl. synonyms/acronyms someone might later search for", "maxItems": 12},
                "content_type": {"type": "string", "enum": CONTENT_TYPES},
                "image_description": {"type": "string", "description": "What the attached images show, including any readable text, chart axes/trends, or figure content. Empty string if no images."},
                "link_summary": {"type": "string", "description": "2-3 sentence summary of the linked page if provided. Empty string otherwise."},
            },
            "required": ["summary", "categories", "tags", "content_type", "image_description", "link_summary"],
        },
    }


def system_prompt(settings: Settings) -> str:
    return (
        "You index someone's saved X (Twitter) bookmarks so they can find them later by vague memory "
        "(\"that chart about solid-state batteries\", \"the repo for PCB autorouting\"). "
        f"{settings.owner_context} Be specific and factual; never invent details not present in the "
        "post, link text, or images. Always call record_bookmark."
    )


def due_items(conn: sqlite3.Connection, limit: int) -> list[Item]:
    rows = conn.execute(
        """SELECT t.pk, t.id, t.author_username, t.text, t.quoted_text, t.quoted_author, t.urls_json, t.media_json, e.attempts
           FROM enrichment e JOIN tweets t ON t.pk = e.tweet_pk
           WHERE e.status = 'pending' AND (e.next_attempt_at IS NULL OR e.next_attempt_at <= ?)
           ORDER BY t.pk DESC LIMIT ?""",
        (utcnow(), limit),
    ).fetchall()
    return [
        Item(r["pk"], r["id"], r["author_username"], r["text"], r["quoted_text"], r["quoted_author"],
             json.loads(r["urls_json"]), json.loads(r["media_json"]), r["attempts"])
        for r in rows
    ]


# ---- context gathering --------------------------------------------------

def _primary_link(urls: list[dict]) -> dict | None:
    for u in urls:
        host = (urlsplit(u.get("expanded_url") or "").hostname or "").lower()
        if host and not host.endswith(("x.com", "twitter.com", "t.co")):
            return u
    return None


def fetch_link(client: httpx.Client, link: dict) -> tuple[str, str, str]:
    """Returns (url, title, text excerpt). Never raises."""
    url = link.get("expanded_url") or ""
    title = link.get("title") or ""
    text = link.get("description") or ""
    try:
        m = _ARXIV.search(url)
        if m:
            url = f"https://arxiv.org/abs/{m.group(1)}"
        if _YT.search(url):
            _, _, body = safefetch.fetch(client, "https://www.youtube.com/oembed?format=json&url=" + quote(url, safe=""))
            meta = json.loads(body or b"{}")
            return url, meta.get("title") or title, f"YouTube video by {meta.get('author_name', '?')}. {text}".strip()
        final, _ctype, body = safefetch.fetch(client, url)
        if not body:
            return final, title or final, text
        html = body.decode("utf-8", errors="replace")
        meta = trafilatura.extract_metadata(html)
        extracted = trafilatura.extract(html, include_comments=False, include_tables=False, favor_precision=True) or ""
        title = (meta.title if meta and meta.title else "") or title
        excerpt = " ".join(extracted.split()[:1200]) or text
        return final, title, excerpt
    except Exception as e:  # noqa: BLE001 - link problems are never fatal
        log.debug("link fetch failed for %s: %s", url, e)
        return url, title, text


def fetch_images(client: httpx.Client, media: list[dict]) -> list[dict]:
    blocks = []
    for m in media[:4]:
        src = m.get("preview_url") or m.get("url")
        if not src or (urlsplit(src).hostname or "") != "pbs.twimg.com":
            continue
        src = src.split("?")[0] + "?name=small"  # ~680px: plenty for reading, ~450 tokens
        try:
            _, ctype, body = safefetch.fetch(client, src, accept_prefixes=("image/",))
        except Exception as e:  # noqa: BLE001
            log.debug("image fetch failed %s: %s", src, e)
            continue
        if body and ctype in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": ctype, "data": base64.b64encode(body).decode()}})
    return blocks


def build_prompt(item: Item, link: tuple[str, str, str] | None, n_images: int) -> str:
    parts = [f"Post by @{item.author or 'unknown'}:\n{item.text or '(no text)'}"]
    if item.quoted_text:
        parts.append(f"It quotes @{item.quoted_author or 'unknown'}:\n{item.quoted_text}")
    alts = [m.get("alt_text") for m in item.media if m.get("alt_text")]
    if alts:
        parts.append("Image alt text: " + " | ".join(alts))
    if link:
        url, title, excerpt = link
        parts.append(f"Linked page: {url}\nTitle: {title}\nExcerpt:\n{excerpt[:7000]}")
    if n_images:
        parts.append(f"{n_images} attached image(s) follow.")
    return "\n\n".join(parts)


# ---- the model call -----------------------------------------------------

def analyze(api: anthropic.Anthropic, settings: Settings, item: Item, http: httpx.Client) -> dict[str, Any]:
    link_meta = _primary_link(item.urls)
    link = fetch_link(http, link_meta) if link_meta else None
    images = fetch_images(http, item.media)
    content: list[dict] = [{"type": "text", "text": build_prompt(item, link, len(images))}, *images]
    tool = _tool_schema(settings.categories())
    try:
        msg = api.messages.create(
            model=settings.enrich_model,
            max_tokens=900,
            system=system_prompt(settings),
            tools=[tool],
            tool_choice={"type": "tool", "name": tool["name"]},
            messages=[{"role": "user", "content": content}],
        )
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError) as e:
        raise FatalEnrichError(f"{type(e).__name__}: {e}") from e
    except anthropic.BadRequestError as e:
        if "credit" in str(e).lower() or "billing" in str(e).lower():
            raise FatalEnrichError(f"Anthropic billing: {e}") from e
        if images:  # a bad image is the usual culprit; retry text-only once
            msg = api.messages.create(
                model=settings.enrich_model, max_tokens=900, system=system_prompt(settings), tools=[tool],
                tool_choice={"type": "tool", "name": tool["name"]},
                messages=[{"role": "user", "content": [{"type": "text", "text": build_prompt(item, link, 0)}]}],
            )
        else:
            raise
    block = next((b for b in msg.content if getattr(b, "type", "") == "tool_use"), None)
    if block is None:
        raise ValueError("model returned no tool call")
    out = repair_tool_input(dict(block.input))
    cats = [c for c in out.get("categories", []) if c in settings.categories()] or ["Other"]
    return {
        "summary": str(out.get("summary", ""))[:1000],
        "categories": cats,
        "tags": sorted({str(t).lower().strip()[:40] for t in out.get("tags", []) if str(t).strip()})[:12],
        "content_type": out.get("content_type") if out.get("content_type") in CONTENT_TYPES else "other",
        "image_desc": _clean_optional(out.get("image_description"), 2000),
        "link_url": link[0] if link else None,
        "link_title": (link[1] if link else None) or None,
        "link_summary": _clean_optional(out.get("link_summary")),
        "model": msg.model,
    }


_LEAK = re.compile(r"</(\w+)>\s*<parameter name=\"(\w+)\">(.*?)(?=</parameter>|<parameter name=|$)", re.DOTALL)


def repair_tool_input(out: dict[str, Any]) -> dict[str, Any]:
    """The model occasionally serialises later tool arguments *inside* a string
    field ("summary...</summary>\n<parameter name="categories">[...]").
    Recover those values and cut the leak out of the string."""
    for key, val in list(out.items()):
        if not isinstance(val, str) or "<parameter name=" not in val:
            continue
        head = re.split(r"</\w+>\s*<parameter name=", val, maxsplit=1)[0]
        for _, name, raw in _LEAK.findall(val):
            raw = raw.strip()
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = raw
            if name not in out or name == key or not out.get(name) or out.get(name) == ["Other"]:
                out[name] = parsed
        out[key] = head.strip()
    return out


def _clean_optional(val: Any, limit: int = 1500) -> str | None:
    """Empty-ish model answers ('', 'none', 'Empty string: no link provided.',
    stray '">' from a leaked tag) become NULL instead of junk search text."""
    s = str(val or "").strip().lstrip('">').strip()
    if not s or re.match(r"^(empty( string)?|none|n/?a|no (link|image)s?\b)", s, re.IGNORECASE):
        return None
    return s[:limit]


def _save_ok(conn: sqlite3.Connection, pk: int, r: dict) -> None:
    with tx(conn):
        conn.execute(
            """UPDATE enrichment SET status='done', last_error=NULL, next_attempt_at=NULL, version=?,
                 summary=?, categories_json=?, tags_json=?, content_type=?, image_desc=?, link_url=?,
                 link_title=?, link_summary=?, model=?, updated_at=? WHERE tweet_pk=?""",
            (ENRICH_VERSION, r["summary"], json.dumps(r["categories"]), json.dumps(r["tags"]), r["content_type"],
             r["image_desc"], r["link_url"], r["link_title"], r["link_summary"], r["model"], utcnow(), pk),
        )
        reindex_fts(conn, pk)


def _save_err(conn: sqlite3.Connection, settings: Settings, item: Item, err: str) -> None:
    attempts = item.attempts + 1
    nxt = datetime.now(UTC) + timedelta(minutes=10 * 2**attempts)
    status = "failed" if attempts >= settings.enrich_max_attempts else "pending"
    with tx(conn):
        conn.execute(
            "UPDATE enrichment SET attempts=?, last_error=?, next_attempt_at=?, status=?, updated_at=? WHERE tweet_pk=?",
            (attempts, err[:500], nxt.strftime("%Y-%m-%dT%H:%M:%SZ"), status, utcnow(), item.pk),
        )


def run(conn: sqlite3.Connection, settings: Settings, *, limit: int | None = None, api: anthropic.Anthropic | None = None) -> dict:
    if not settings.anthropic_api_key.get_secret_value() and api is None:
        return {"skipped": "XBM_ANTHROPIC_API_KEY not set"}
    api = api or anthropic.Anthropic(api_key=settings.anthropic_api_key.get_secret_value(), max_retries=4, timeout=90)
    items = due_items(conn, limit or settings.enrich_batch_limit)
    if not items:
        return {"done": 0, "errors": 0}
    deadline = time.monotonic() + settings.enrich_time_budget_s
    done = errors = 0
    http = safefetch.make_client()
    try:
        # Keep at most `concurrency` calls in flight and stop submitting at the
        # time budget, so a big backlog can't make an hourly run overlap the next.
        # All DB writes happen on this thread; workers only do network I/O.
        with ThreadPoolExecutor(max_workers=settings.enrich_concurrency) as pool:
            queue = iter(items)
            inflight: dict = {}

            def submit_next() -> None:
                if time.monotonic() < deadline:
                    nxt = next(queue, None)
                    if nxt is not None:
                        inflight[pool.submit(analyze, api, settings, nxt, http)] = nxt

            for _ in range(settings.enrich_concurrency):
                submit_next()
            while inflight:
                finished, _ = wait(list(inflight), return_when=FIRST_COMPLETED)
                for fut in finished:
                    item = inflight.pop(fut)
                    try:
                        _save_ok(conn, item.pk, fut.result())
                        done += 1
                    except FatalEnrichError:
                        for f in inflight:
                            f.cancel()
                        raise
                    except Exception as e:  # noqa: BLE001
                        errors += 1
                        log.warning("enrich %s failed: %s", item.id, e)
                        _save_err(conn, settings, item, f"{type(e).__name__}: {e}")
                    submit_next()
    finally:
        http.close()
    remaining = conn.execute("SELECT COUNT(*) FROM enrichment WHERE status='pending'").fetchone()[0]
    log.info("enrich: %d done, %d errors, %d still pending", done, errors, remaining)
    return {"done": done, "errors": errors, "pending": remaining}
