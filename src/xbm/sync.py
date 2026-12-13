"""Incremental sync of bookmarks and likes.

Cost model (X pay-per-use, Owned Reads $0.001/post, deduped per UTC day):
  1. probe: newest `x_probe_size` items, no expansions  -> ~$0.005/day per kind
  2. only if the probe shows something new, page through with expansions
     until a page contains an item we already have. Expanded authors are
     billed per user (~$0.01), so new items cost roughly a cent each.
X only exposes the newest ~800 bookmarks via the API, so anything older must
come from the one-time browser backfill (see backfill.py). The first likes
import is limited to `x_likes_initial_pages`; `backfill_likes` goes deeper on
demand and resumes where it stopped.
"""

from __future__ import annotations

import logging
import sqlite3

from .config import Settings
from .db import kv_get, kv_set, tx
from .normalize import from_api_page
from .store import upsert_saved
from .xapi import XApiError, XClient

log = logging.getLogger("xbm.sync")
MAX_PAGES = 12  # 1,200 > the API's ~800 bookmark ceiling; hard stop against loops
TABLE = {"bookmark": "bookmarks", "like": "likes"}


def known_ids(conn: sqlite3.Connection, ids: list[str], kind: str = "bookmark") -> set[str]:
    if not ids:
        return set()
    q = f"SELECT id FROM tweets t JOIN {TABLE[kind]} b ON b.tweet_pk = t.pk WHERE id IN ({','.join('?' * len(ids))})"
    return {r[0] for r in conn.execute(q, ids)}


def _page(xc: XClient, kind: str, **kw) -> dict:
    return xc.likes_page(**kw) if kind == "like" else xc.bookmarks_page(**kw)


def sync(conn: sqlite3.Connection, settings: Settings, client: XClient | None = None, *, kind: str = "bookmark") -> dict:
    xc = client or XClient(conn, settings)
    probe = _page(xc, kind, max_results=settings.x_probe_size, full=False)
    probe_ids = [t["id"] for t in probe.get("data") or []]
    if not probe_ids:
        return {"new": 0, "requests": xc.requests, "note": f"no {TABLE[kind]} returned"}
    if set(probe_ids) <= known_ids(conn, probe_ids, kind):
        return {"new": 0, "requests": xc.requests}

    initial = conn.execute(f"SELECT COUNT(*) FROM {TABLE[kind]}").fetchone()[0] == 0
    max_pages = settings.x_likes_initial_pages if (kind == "like" and initial) else MAX_PAGES
    total_new, token, pages = 0, None, 0
    while pages < max_pages:
        size = settings.x_likes_initial_size if (kind == "like" and initial) else settings.x_page_size
        page = _page(xc, kind, max_results=size, pagination_token=token, full=True)
        pages += 1
        tweets = from_api_page(page)
        ids = [t["id"] for t in tweets]
        already = known_ids(conn, ids, kind)
        res = upsert_saved(conn, [t for t in tweets if t["id"] not in already], source="api", kind=kind,
                           stamp_seen=not initial)
        total_new += res["added"]
        token = (page.get("meta") or {}).get("next_token")
        if already or not token:
            break
    if kind == "like" and initial and token:
        with tx(conn):
            kv_set(conn, "likes_backfill_token", token)  # where `backfill_likes` resumes
    log.info("sync %s: %d new in %d page(s)", kind, total_new, pages)
    return {"new": total_new, "pages": pages, "requests": xc.requests}


def backfill_likes(conn: sqlite3.Connection, settings: Settings, pages: int, client: XClient | None = None) -> dict:
    """Read older likes, `pages` x 100, resuming from the last stored cursor."""
    xc = client or XClient(conn, settings)
    token = kv_get(conn, "likes_backfill_token")
    total_new = done = 0
    while done < pages:
        try:
            page = xc.likes_page(max_results=100, pagination_token=token, full=True)
        except XApiError:
            if token is None:
                raise
            log.warning("stored likes cursor rejected; restarting from newest")
            token = None
            continue
        done += 1
        tweets = from_api_page(page)
        res = upsert_saved(conn, tweets, source="api", kind="like", stamp_seen=False)
        total_new += res["added"]
        token = (page.get("meta") or {}).get("next_token")
        with tx(conn):
            kv_set(conn, "likes_backfill_token", token)
        if not token:
            break
    return {"new": total_new, "pages": done, "exhausted": token is None, "requests": xc.requests}
