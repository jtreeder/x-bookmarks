"""Turn X payloads (official API v2, and the web app's GraphQL responses used for
the one-time backfill) into one flat tweet dict.

The GraphQL parser is deliberately schema-tolerant: it walks the whole JSON
looking for tweet-shaped objects instead of hard-coding a path, because X
reshuffles those responses without notice.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

TWITTER_EPOCH_MS = 1288834974657
_TCO = re.compile(r"https://t\.co/[A-Za-z0-9]+")
_STATUS_URL = re.compile(r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/]+/status/(\d+)", re.IGNORECASE)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def snowflake_time(value: str | int | None, *, min_year: int = 2011) -> str | None:
    """Decode a Twitter snowflake (tweet id or bookmark sortIndex) to ISO time,
    or None if it does not decode to a plausible timestamp."""
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    ms = (n >> 22) + TWITTER_EPOCH_MS
    try:
        dt = datetime.fromtimestamp(ms / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    now = datetime.now(UTC)
    if dt.year < min_year or (dt - now).total_seconds() > 86400:
        return None
    return iso(dt)


def _empty(tweet_id: str) -> dict[str, Any]:
    return {
        "id": tweet_id,
        "author_id": None,
        "author_username": None,
        "author_name": None,
        "text": "",
        "created_at": snowflake_time(tweet_id),
        "lang": None,
        "conversation_id": None,
        "quoted_id": None,
        "quoted_text": None,
        "quoted_author": None,
        "urls": [],
        "media": [],
        "raw": None,
    }


def _external_urls(urls: Iterable[dict], quoted_id: str | None) -> list[dict]:
    out, seen = [], set()
    for u in urls:
        exp = u.get("unwound_url") or u.get("expanded_url") or u.get("url")
        if not exp or exp in seen:
            continue
        if u.get("media_key"):
            continue  # link to the tweet's own photo/video
        m = _STATUS_URL.match(exp)
        if m and quoted_id and m.group(1) == quoted_id:
            continue  # the quote-tweet link
        if re.match(r"https?://(?:x|twitter)\.com/[^/]+/status/\d+/(?:photo|video)/", exp, re.IGNORECASE):
            continue
        seen.add(exp)
        out.append(
            {
                "url": u.get("url"),
                "expanded_url": exp,
                "display_url": u.get("display_url"),
                "title": u.get("title"),
                "description": u.get("description"),
            }
        )
    return out


def _clean_text(text: str, urls: Iterable[dict], media_tco: Iterable[str]) -> str:
    """Expand t.co links and drop the trailing media links X appends."""
    for t in media_tco:
        if t:
            text = text.replace(t, "")
    for u in urls:
        short, exp = u.get("url"), u.get("expanded_url")
        if short and exp:
            text = text.replace(short, exp)
    return text.strip()


# ---------------------------------------------------------------------------
# Official API v2  (GET /2/users/:id/bookmarks)
# ---------------------------------------------------------------------------

def from_api_page(page: dict) -> list[dict]:
    inc = page.get("includes") or {}
    users = {u["id"]: u for u in inc.get("users", [])}
    media = {m["media_key"]: m for m in inc.get("media", [])}
    ref_tweets = {t["id"]: t for t in inc.get("tweets", [])}
    out = []
    for t in page.get("data") or []:
        d = _empty(t["id"])
        author = users.get(t.get("author_id") or "", {})
        quoted_id = next(
            (r["id"] for r in t.get("referenced_tweets", []) if r.get("type") == "quoted"), None
        )
        note = (t.get("note_tweet") or {})
        ent = (note.get("entities") if note.get("text") else None) or t.get("entities") or {}
        urls = _external_urls(ent.get("urls", []), quoted_id)
        media_tco = [u.get("url") for u in ent.get("urls", []) if u.get("media_key")]
        text = note.get("text") or t.get("text") or ""
        d.update(
            author_id=t.get("author_id"),
            author_username=author.get("username"),
            author_name=author.get("name"),
            text=_clean_text(text, ent.get("urls", []), media_tco),
            created_at=(t.get("created_at") or "").replace(".000Z", "Z") or d["created_at"],
            lang=t.get("lang"),
            conversation_id=t.get("conversation_id"),
            quoted_id=quoted_id,
            urls=urls,
            raw=t,
        )
        if quoted_id and quoted_id in ref_tweets:
            q = ref_tweets[quoted_id]
            qa = users.get(q.get("author_id") or "", {})
            d["quoted_text"] = (q.get("note_tweet") or {}).get("text") or q.get("text")
            d["quoted_author"] = qa.get("username")
        for key in (t.get("attachments") or {}).get("media_keys", []):
            m = media.get(key)
            if not m:
                continue
            d["media"].append(
                {
                    "type": m.get("type"),
                    "url": m.get("url") or m.get("preview_image_url"),
                    "preview_url": m.get("preview_image_url") or m.get("url"),
                    "alt_text": m.get("alt_text"),
                }
            )
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# Web GraphQL (one-time backfill from the browser)
# ---------------------------------------------------------------------------

def _unwrap(result: Any) -> dict | None:
    if not isinstance(result, dict):
        return None
    if result.get("__typename") == "TweetWithVisibilityResults" or (
        "tweet" in result and "rest_id" not in result
    ):
        return _unwrap(result.get("tweet"))
    if "rest_id" in result and isinstance(result.get("legacy"), dict):
        return result
    return None


def _gql_user(tw: dict) -> dict:
    u = (((tw.get("core") or {}).get("user_results") or {}).get("result")) or {}
    if u.get("__typename") == "UserUnavailable":
        return {}
    legacy, core = u.get("legacy") or {}, u.get("core") or {}
    return {
        "id": u.get("rest_id"),
        "username": core.get("screen_name") or legacy.get("screen_name"),
        "name": core.get("name") or legacy.get("name"),
    }


def _gql_text_and_urls(tw: dict) -> tuple[str, list[dict], list[str]]:
    legacy = tw.get("legacy") or {}
    note = ((tw.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result") or {}
    media_tco = [m.get("url") for m in (legacy.get("extended_entities") or legacy.get("entities") or {}).get("media", [])]
    if note.get("text"):
        urls = (note.get("entity_set") or {}).get("urls", []) or (legacy.get("entities") or {}).get("urls", [])
        return note["text"], urls, media_tco
    return legacy.get("full_text") or "", (legacy.get("entities") or {}).get("urls", []), media_tco


def from_gql_tweet(result: Any) -> dict | None:
    tw = _unwrap(result)
    if not tw:
        return None
    legacy = tw["legacy"]
    d = _empty(str(tw["rest_id"]))
    user = _gql_user(tw)
    text, raw_urls, media_tco = _gql_text_and_urls(tw)
    quoted = _unwrap((tw.get("quoted_status_result") or {}).get("result"))
    quoted_id = str(quoted["rest_id"]) if quoted else legacy.get("quoted_status_id_str")
    created = legacy.get("created_at")
    try:
        created_iso = iso(parsedate_to_datetime(created)) if created else d["created_at"]
    except (TypeError, ValueError):
        created_iso = d["created_at"]
    card_urls = []
    card = ((tw.get("card") or {}).get("legacy") or {})
    if card:
        vals = {b.get("key"): (b.get("value") or {}).get("string_value") for b in card.get("binding_values", [])}
        if vals.get("card_url") or card.get("url"):
            card_urls = [{"url": card.get("url"), "title": vals.get("title"), "description": vals.get("description")}]
    urls = _external_urls(raw_urls, quoted_id)
    # attach card title/description to the matching t.co link, if any
    for cu in card_urls:
        for u in urls:
            if cu["url"] and u.get("url") == cu["url"]:
                u["title"] = u.get("title") or cu["title"]
                u["description"] = u.get("description") or cu["description"]
    d.update(
        author_id=user.get("id"),
        author_username=user.get("username"),
        author_name=user.get("name"),
        text=_clean_text(text, raw_urls, media_tco),
        created_at=created_iso,
        lang=legacy.get("lang"),
        conversation_id=legacy.get("conversation_id_str"),
        quoted_id=quoted_id,
        urls=urls,
        raw=tw,
    )
    if quoted:
        qt, qurls, qmedia = _gql_text_and_urls(quoted)
        d["quoted_text"] = _clean_text(qt, qurls, qmedia)
        d["quoted_author"] = _gql_user(quoted).get("username")
    for m in (legacy.get("extended_entities") or legacy.get("entities") or {}).get("media", []):
        d["media"].append(
            {
                "type": {"animated_gif": "animated_gif", "video": "video"}.get(m.get("type"), "photo"),
                "url": m.get("media_url_https"),
                "preview_url": m.get("media_url_https"),
                "alt_text": m.get("ext_alt_text"),
            }
        )
    return d


def _walk(obj: Any) -> Iterator[Any]:
    stack = [obj]
    while stack:
        cur = stack.pop()
        yield cur
        if isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(reversed(cur))


def from_gql_payloads(payloads: Iterable[Any]) -> list[dict]:
    """Extract bookmarked tweets (with sortIndex) from captured Bookmarks
    GraphQL responses. Order is preserved (newest bookmark first)."""
    out: dict[str, dict] = {}
    for payload in payloads:
        for node in _walk(payload):
            if not (isinstance(node, dict) and str(node.get("entryId", "")).startswith("tweet-")):
                continue
            content = node.get("content") or {}
            item = content.get("itemContent") or (content.get("item") or {}).get("itemContent") or {}
            d = from_gql_tweet((item.get("tweet_results") or {}).get("result"))
            if not d or d["id"] in out:
                continue
            d["sort_index"] = node.get("sortIndex")
            # bookmarks launched in 2018; anything earlier means sortIndex isn't a timestamp
            d["bookmarked_at_est"] = snowflake_time(node.get("sortIndex"), min_year=2018)
            out[d["id"]] = d
    return list(out.values())


def from_generic_rows(rows: Iterable[dict]) -> list[dict]:
    """Last-resort importer for third-party exporter CSV/JSON (id or url + text)."""
    out = []
    for r in rows:
        low = {str(k).lower().strip(): v for k, v in r.items()}
        tid = str(low.get("id") or low.get("tweet_id") or low.get("rest_id") or "").strip()
        if not tid:
            m = _STATUS_URL.search(str(low.get("url") or low.get("tweet_url") or low.get("link") or ""))
            tid = m.group(1) if m else ""
        if not tid.isdigit():
            continue
        d = _empty(tid)
        d["text"] = str(low.get("text") or low.get("full_text") or low.get("content") or "")
        d["author_username"] = (str(low.get("username") or low.get("screen_name") or low.get("author") or "").lstrip("@") or None)
        d["author_name"] = low.get("name") or low.get("author_name")
        d["raw"] = r
        out.append(d)
    return out
