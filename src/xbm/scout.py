"""Scout: a daily, budget-capped X search for Bay Area events, groups and people
that match the owner's interests, triaged by Claude.

Cost control (X pay-per-use: $0.005 per post read, $0.01 per user read; both
deduplicated per UTC day):
  * every query remembers its newest id and asks only for newer posts (since_id),
  * no author expansion on search; usernames are fetched only for posts that
    score high enough to be shown,
  * a hard daily cap on posts read, checked before every request.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import anthropic

from .config import Settings
from .db import tx, utcnow
from .xapi import API, XApiError, XClient, access_token

log = logging.getLogger("xbm.scout")

BAY = '(SF OR "San Francisco" OR "Bay Area" OR Berkeley OR Oakland OR "Palo Alto" OR Stanford)'
EVENTISH = '(meetup OR mixer OR "happy hour" OR salon OR "demo night" OR hackathon OR seminar OR RSVP OR "lu.ma" OR "luma.com")'
BASE = "-is:retweet -is:reply lang:en"

DEFAULT_QUERIES: dict[str, str] = {
    "neurotech": f'(neurotech OR BCI OR "brain-computer interface" OR neuroengineering OR "neural interface") {EVENTISH} {BAY} {BASE}',
    "implants_medtech": f'("neural implant" OR bioelectronics OR "medical device" OR medtech OR neuromodulation) {EVENTISH} {BAY} {BASE}',
    "hardware": f'("hard tech" OR hardtech OR "deep tech" OR deeptech OR "hardware startup" OR "hardware founders") {EVENTISH} {BAY} {BASE}',
    "physical_ai": f'("physical AI" OR robotics OR humanoid OR "embodied AI") {EVENTISH} {BAY} {BASE}',
    "materials": f'("materials science" OR microfabrication OR MEMS OR "thin film" OR nanofab OR semiconductor) {EVENTISH} {BAY} {BASE}',
    "ai_for_hardware": f'("AI for hardware" OR "hardware design" OR "chip design" OR PCB OR EDA OR "CAD") (AI OR LLM OR agents) {EVENTISH} {BAY} {BASE}',
    "jpm_neuro": f'(neuro OR neurotech OR BCI OR medtech) (JPM OR "JP Morgan Healthcare" OR "JPMorgan Healthcare") (party OR reception OR dinner OR "lu.ma" OR RSVP) {BASE}',
    "luma_links": f'(url:"lu.ma" OR url:"luma.com") (neuro OR neurotech OR BCI OR robotics OR hardware OR materials OR biotech) {BASE}',
}

KINDS = ["event", "group", "person", "opportunity", "noise"]


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def usage(conn: sqlite3.Connection, day: str | None = None) -> dict:
    row = conn.execute("SELECT posts, users FROM scout_usage WHERE day = ?", (day or _today(),)).fetchone()
    return {"posts": row["posts"] if row else 0, "users": row["users"] if row else 0}


def _add_usage(conn: sqlite3.Connection, posts: int = 0, users: int = 0) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO scout_usage(day, posts, users) VALUES(?, ?, ?) ON CONFLICT(day) DO UPDATE SET "
            "posts = posts + excluded.posts, users = users + excluded.users",
            (_today(), posts, users),
        )


def month_cost(conn: sqlite3.Connection) -> float:
    since = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%d")
    r = conn.execute("SELECT COALESCE(SUM(posts),0), COALESCE(SUM(users),0) FROM scout_usage WHERE day >= ?", (since,)).fetchone()
    return round(r[0] * 0.005 + r[1] * 0.010, 2)


# ---- fetch -----------------------------------------------------------------

def _search(xc: XClient, query: str, since_id: str | None, max_results: int) -> dict:
    params: dict[str, Any] = {
        "query": query,
        "max_results": max(10, min(100, max_results)),
        "tweet.fields": "created_at,author_id,entities",
    }
    if since_id:
        params["since_id"] = since_id
    for attempt in range(5):
        token, _ = access_token(xc.conn, xc.settings, client=xc.http)
        r = xc.http.get(f"{API}/tweets/search/recent", params=params, headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 200:
            return r.json()
        if r.status_code == 429:
            time.sleep(min(900, max(1, int(r.headers.get("x-rate-limit-reset", time.time() + 60)) - int(time.time()) + 1)))
            continue
        if r.status_code == 402 or (r.status_code == 403 and "credit" in r.text.lower()):
            raise XApiError(f"X API credits exhausted or spend cap reached: HTTP {r.status_code}")
        if r.status_code >= 500:
            time.sleep(2**attempt)
            continue
        raise XApiError(f"search HTTP {r.status_code}: {r.text[:300]}")
    raise XApiError("search failed after retries")


def fetch(conn: sqlite3.Connection, settings: Settings, queries: dict[str, str], *, xc: XClient | None = None) -> dict:
    xc = xc or XClient(conn, settings)
    cap = settings.scout_daily_post_cap
    new_total, skipped = 0, []
    for name, q in queries.items():
        used = usage(conn)["posts"]
        if used >= cap:
            skipped.append(name)
            continue
        row = conn.execute("SELECT since_id FROM scout_queries WHERE name = ?", (name,)).fetchone()
        since_id = row["since_id"] if row else None
        # first run of a query: a small look-back only, never the full 7 days
        page = _search(xc, q, since_id, min(settings.scout_per_query if since_id else 10, cap - used))
        data = page.get("data") or []
        _add_usage(conn, posts=len(data))
        newest = (page.get("meta") or {}).get("newest_id") or since_id
        with tx(conn):
            for t in data:
                urls = [u.get("unwound_url") or u.get("expanded_url") for u in (t.get("entities") or {}).get("urls", [])]
                cur = conn.execute(
                    "INSERT OR IGNORE INTO scout_posts(id, query, author_id, text, created_at, urls_json, first_seen) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (t["id"], name, t.get("author_id"), t.get("text", ""), t.get("created_at"),
                     json.dumps([u for u in urls if u]), utcnow()),
                )
                new_total += cur.rowcount
            conn.execute(
                "INSERT INTO scout_queries(name, since_id, last_run) VALUES(?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET since_id = excluded.since_id, last_run = excluded.last_run",
                (name, newest, utcnow()),
            )
    return {"new_posts": new_total, "posts_read_today": usage(conn)["posts"], "skipped_for_cap": skipped}


# ---- triage ----------------------------------------------------------------

def interest_profile(conn: sqlite3.Connection, settings: Settings) -> str:
    cats = conn.execute(
        "SELECT j.value, COUNT(*) n FROM enrichment e, json_each(e.categories_json) j GROUP BY j.value ORDER BY n DESC LIMIT 8"
    ).fetchall()
    tags = conn.execute(
        """SELECT j.value, COUNT(*) n FROM enrichment e JOIN tweets t ON t.pk = e.tweet_pk, json_each(e.tags_json) j
           WHERE EXISTS (SELECT 1 FROM json_each(e.categories_json) c WHERE c.value IN
             ('Neurotech & BCI','Bioelectronics & implants','Materials & microfabrication','Semiconductors & hardware','AI & ML'))
           GROUP BY j.value ORDER BY n DESC LIMIT 40"""
    ).fetchall()
    return (
        f"{settings.owner_context}\n"
        f"Career interests: {settings.scout_interests}\n"
        f"Lives in Oakland; prefers East Bay, then San Francisco; South Bay only if clearly high-value.\n"
        f"Top bookmark categories: {', '.join(r[0] for r in cats)}\n"
        f"Frequent topics in his technical bookmarks: {', '.join(r[0] for r in tags)}"
    )


TRIAGE_TOOL = {
    "name": "record_triage",
    "description": "Record one triage verdict per post.",
    "input_schema": {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "kind": {"type": "string", "enum": KINDS},
                        "score": {"type": "integer", "minimum": 0, "maximum": 10,
                                  "description": "Value to THIS person's career: 9-10 must-attend/must-follow, 7-8 strong, <=4 noise"},
                        "reason": {"type": "string", "description": "One clause: why it matters to him (or why not)."},
                        "event": {
                            "type": "object",
                            "description": "Only for kind=event. Leave fields empty if the post doesn't say.",
                            "properties": {
                                "title": {"type": "string"},
                                "date": {"type": "string", "description": "YYYY-MM-DD if stated or unambiguous"},
                                "time": {"type": "string"},
                                "venue": {"type": "string"},
                                "city": {"type": "string"},
                                "in_bay_area": {"type": "boolean"},
                                "link": {"type": "string", "description": "RSVP/event URL from the post"},
                                "cost": {"type": "string"},
                            },
                        },
                    },
                    "required": ["id", "kind", "score", "reason"],
                },
            }
        },
        "required": ["items"],
    },
}


def _triage_batch(api: anthropic.Anthropic, settings: Settings, profile: str, posts: list[sqlite3.Row]) -> list[dict]:
    today = _today()
    body = "\n\n".join(
        f"[id {p['id']}] posted {p['created_at']}\n{p['text']}\nlinks: {', '.join(json.loads(p['urls_json'])) or 'none'}"
        for p in posts
    )
    msg = api.messages.create(
        model=settings.enrich_model,
        max_tokens=2500,
        system=(
            "You screen public X posts for one person looking for in-person Bay Area events, groups and people "
            "that would genuinely help his career. Be strict: generic startup mixers, crypto, webinars, hiring spam, "
            f"and events outside the Bay Area are noise unless exceptional. Today is {today}. Never invent dates, "
            "venues or links that the post does not contain. Call record_triage with one item per post.\n\n"
            f"About him:\n{profile}"
        ),
        tools=[TRIAGE_TOOL],
        tool_choice={"type": "tool", "name": "record_triage"},
        messages=[{"role": "user", "content": body}],
    )
    block = next((b for b in msg.content if getattr(b, "type", "") == "tool_use"), None)
    return list((block.input or {}).get("items", [])) if block else []


def triage(conn: sqlite3.Connection, settings: Settings, *, api: anthropic.Anthropic | None = None, batch: int = 10) -> dict:
    pending = conn.execute("SELECT * FROM scout_posts WHERE triaged = 0 ORDER BY id LIMIT 300").fetchall()
    if not pending:
        return {"triaged": 0}
    api = api or anthropic.Anthropic(api_key=settings.anthropic_api_key.get_secret_value(), max_retries=4, timeout=120)
    profile = interest_profile(conn, settings)
    done = 0
    for i in range(0, len(pending), batch):
        chunk = pending[i : i + batch]
        verdicts = {str(v.get("id")): v for v in _triage_batch(api, settings, profile, chunk)}
        with tx(conn):
            for p in chunk:
                v = verdicts.get(p["id"]) or {"kind": "noise", "score": 0, "reason": "no verdict returned"}
                ev = v.get("event") if v.get("kind") == "event" else None
                date = (ev or {}).get("date") or None
                if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                    date = None
                conn.execute(
                    "UPDATE scout_posts SET triaged = 1, kind = ?, score = ?, reason = ?, event_json = ?, event_date = ? WHERE id = ?",
                    (v.get("kind") if v.get("kind") in KINDS else "noise", int(v.get("score") or 0), str(v.get("reason", ""))[:300],
                     json.dumps(ev) if ev else None, date, p["id"]),
                )
                done += 1
    return {"triaged": done}


def resolve_authors(conn: sqlite3.Connection, settings: Settings, xc: XClient | None = None, min_score: int = 7) -> dict:
    """Fetch usernames only for posts that will actually be shown (1 user read each)."""
    rows = conn.execute(
        "SELECT DISTINCT author_id FROM scout_posts WHERE username IS NULL AND author_id IS NOT NULL AND score >= ?", (min_score,)
    ).fetchall()
    ids = [r[0] for r in rows][:100]
    if not ids:
        return {"users": 0}
    xc = xc or XClient(conn, settings)
    token, _ = access_token(conn, settings, client=xc.http)
    r = xc.http.get(f"{API}/users", params={"ids": ",".join(ids), "user.fields": "username,name,description"},
                    headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        log.warning("user lookup failed: HTTP %s", r.status_code)
        return {"users": 0}
    users = r.json().get("data") or []
    _add_usage(conn, users=len(users))
    with tx(conn):
        for u in users:
            conn.execute("UPDATE scout_posts SET username = ? WHERE author_id = ?", (u["username"], u["id"]))
    return {"users": len(users)}


# ---- feed ------------------------------------------------------------------

def _item(r: sqlite3.Row) -> dict:
    d = {
        "kind": r["kind"], "score": r["score"], "why": r["reason"],
        "post": f"https://x.com/{r['username'] or 'i'}/status/{r['id']}",
        "author": f"@{r['username']}" if r["username"] else None,
        "text": r["text"][:500], "links": json.loads(r["urls_json"]), "found": r["first_seen"],
    }
    if r["event_json"]:
        d["event"] = json.loads(r["event_json"])
    return {k: v for k, v in d.items() if v not in (None, [], "")}


def feed(conn: sqlite3.Connection, settings: Settings, *, min_score: int = 7, days: int = 7) -> dict:
    today = _today()
    since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    events = conn.execute(
        """SELECT * FROM scout_posts WHERE kind = 'event' AND score >= ?
           AND (event_date IS NULL OR event_date >= ?) AND first_seen >= ?
           ORDER BY score DESC, event_date""", (min_score, today, since)
    ).fetchall()
    others = conn.execute(
        """SELECT * FROM scout_posts WHERE kind IN ('group','person','opportunity') AND score >= ? AND first_seen >= ?
           ORDER BY score DESC LIMIT 15""", (min_score, since)
    ).fetchall()
    return {
        "generated": utcnow(),
        "window_days": days,
        "events": [_item(r) for r in events],
        "people_groups_opportunities": [_item(r) for r in others],
        "upgrade_suggestion": upgrade_suggestion(conn),
        "cost_last_30d_usd": month_cost(conn),
    }


def upgrade_suggestion(conn: sqlite3.Connection) -> str | None:
    """'Start lean, auto-suggest upgrade': recommend a curated X List once the
    same accounts keep producing relevant posts (they'd be better followed
    directly than caught by keyword luck)."""
    since = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        """SELECT author_id, COALESCE(username, author_id) who, COUNT(*) n FROM scout_posts
           WHERE score >= 6 AND first_seen >= ? AND author_id IS NOT NULL
           GROUP BY author_id HAVING n >= 2 ORDER BY n DESC""", (since,)
    ).fetchall()
    if len(rows) < 8:
        return None
    names = ", ".join(f"@{r['who']}" if not str(r["who"]).isdigit() else r["who"] for r in rows[:10])
    return (f"{len(rows)} accounts posted 2+ relevant items in 30 days ({names}…). Following them as an X List "
            f"(~$30/mo more) would catch posts that keyword search misses.")


def run(conn: sqlite3.Connection, settings: Settings) -> dict:
    queries = dict(DEFAULT_QUERIES)
    out = {"fetch": fetch(conn, settings, queries)}
    out["triage"] = triage(conn, settings)
    out["authors"] = resolve_authors(conn, settings)
    f = feed(conn, settings, days=2)
    out["new_hits"] = len(f["events"]) + len(f["people_groups_opportunities"])
    out["cost_last_30d_usd"] = month_cost(conn)
    return out
