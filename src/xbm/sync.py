"""Incremental bookmark sync.

Cost model (X pay-per-use, Owned Reads $0.001/post, deduped per UTC day):
  1. probe: newest `x_probe_size` bookmarks, no expansions  -> ~$0.005/day max
  2. only if the probe shows something new, page through with expansions
     until a page contains a bookmark we already have.
X only exposes the newest ~800 bookmarks via the API, so anything older must
come from the one-time browser backfill (see backfill.py).
"""

from __future__ import annotations

import logging
import sqlite3

from .config import Settings
from .normalize import from_api_page
from .store import upsert_bookmarks
from .xapi import XClient

log = logging.getLogger("xbm.sync")
MAX_PAGES = 12  # 1,200 > the API's ~800 ceiling; hard stop against loops


def known_ids(conn: sqlite3.Connection, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    q = f"SELECT id FROM tweets t JOIN bookmarks b ON b.tweet_pk = t.pk WHERE id IN ({','.join('?' * len(ids))})"
    return {r[0] for r in conn.execute(q, ids)}


def sync(conn: sqlite3.Connection, settings: Settings, client: XClient | None = None) -> dict:
    xc = client or XClient(conn, settings)
    probe = xc.bookmarks_page(max_results=settings.x_probe_size, full=False)
    probe_ids = [t["id"] for t in probe.get("data") or []]
    if not probe_ids:
        return {"new": 0, "requests": xc.requests, "note": "no bookmarks returned"}
    if set(probe_ids) <= known_ids(conn, probe_ids):
        return {"new": 0, "requests": xc.requests}

    initial = conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0] == 0
    total_new, token, pages = 0, None, 0
    while pages < MAX_PAGES:
        page = xc.bookmarks_page(max_results=settings.x_page_size, pagination_token=token, full=True)
        pages += 1
        tweets = from_api_page(page)
        ids = [t["id"] for t in tweets]
        already = known_ids(conn, ids)
        res = upsert_bookmarks(conn, [t for t in tweets if t["id"] not in already], source="api", stamp_seen=not initial)
        total_new += res["new"]
        token = (page.get("meta") or {}).get("next_token")
        if already or not token:
            break
    log.info("sync: %d new bookmarks in %d page(s)", total_new, pages)
    return {"new": total_new, "pages": pages, "requests": xc.requests}
