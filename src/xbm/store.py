"""Write path for tweets, bookmarks, likes and the FTS index."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import tx, utcnow

_TWEET_COLS = ["author_id", "author_username", "author_name", "text", "created_at", "lang", "conversation_id", "quoted_id", "quoted_text", "quoted_author"]


def upsert_bookmarks(
    conn: sqlite3.Connection, tweets: list[dict[str, Any]], source: str, *, stamp_seen: bool = True
) -> dict[str, int]:
    return upsert_saved(conn, tweets, source, kind="bookmark", stamp_seen=stamp_seen)


def upsert_saved(
    conn: sqlite3.Connection, tweets: list[dict[str, Any]], source: str, *, kind: str = "bookmark",
    stamp_seen: bool = True,
) -> dict[str, int]:
    """Idempotent. New tweets get a pending enrichment row. Existing rows are
    only filled in (never blanked) so a sparse import can't erase a rich one."""
    now = utcnow()
    new = updated = added = 0
    table = "likes" if kind == "like" else "bookmarks"
    with tx(conn):
        for d in tweets:
            row = conn.execute("SELECT pk FROM tweets WHERE id = ?", (d["id"],)).fetchone()
            vals = {c: d.get(c) for c in _TWEET_COLS}
            urls_json = json.dumps(d.get("urls") or [])
            media_json = json.dumps(d.get("media") or [])
            raw_json = json.dumps(d.get("raw"), separators=(",", ":")) if d.get("raw") is not None else None
            if row is None:
                cur = conn.execute(
                    f"INSERT INTO tweets(id, {', '.join(_TWEET_COLS)}, urls_json, media_json, raw_json, source, updated_at) "
                    f"VALUES(?, {', '.join('?' * len(_TWEET_COLS))}, ?, ?, ?, ?, ?)",
                    (d["id"], *vals.values(), urls_json, media_json, raw_json, source, now),
                )
                pk = cur.lastrowid
                new += 1
            else:
                pk = row["pk"]
                sets = ", ".join(f"{c} = COALESCE(NULLIF(?, ''), {c})" for c in _TWEET_COLS)
                conn.execute(
                    f"UPDATE tweets SET {sets}, "
                    "urls_json = CASE WHEN ? != '[]' THEN ? ELSE urls_json END, "
                    "media_json = CASE WHEN ? != '[]' THEN ? ELSE media_json END, "
                    "raw_json = COALESCE(raw_json, ?), updated_at = ? WHERE pk = ?",
                    (*vals.values(), urls_json, urls_json, media_json, media_json, raw_json, now, pk),
                )
                updated += 1
            # The API has no bookmark timestamp. "First seen by an hourly sync" is a
            # good proxy for new saves, but meaningless for the initial import
            # (everything would read as "today"), where post date is the better proxy.
            added += conn.execute(f"SELECT 1 FROM {table} WHERE tweet_pk = ?", (pk,)).fetchone() is None
            est = d.get("bookmarked_at_est") or (now if source == "api" and stamp_seen else None)
            if kind == "like":
                conn.execute(
                    "INSERT INTO likes(tweet_pk, first_seen_at, liked_at_est) VALUES(?, ?, ?) "
                    "ON CONFLICT(tweet_pk) DO UPDATE SET liked_at_est = COALESCE(likes.liked_at_est, excluded.liked_at_est)",
                    (pk, now, est),
                )
            else:
                conn.execute(
                    "INSERT INTO bookmarks(tweet_pk, first_seen_at, bookmarked_at_est, sort_index) VALUES(?, ?, ?, ?) "
                    "ON CONFLICT(tweet_pk) DO UPDATE SET "
                    "  bookmarked_at_est = COALESCE(bookmarks.bookmarked_at_est, excluded.bookmarked_at_est), "
                    "  sort_index = COALESCE(bookmarks.sort_index, excluded.sort_index)",
                    (pk, now, est, d.get("sort_index")),
                )
            conn.execute("INSERT OR IGNORE INTO enrichment(tweet_pk) VALUES(?)", (pk,))
            reindex_fts(conn, pk)
    return {"new": new, "updated": updated, "added": added}


def reindex_fts(conn: sqlite3.Connection, pk: int) -> None:
    r = conn.execute(
        """SELECT t.text, t.quoted_text, t.author_username, t.author_name, t.quoted_author, t.urls_json,
                  t.media_json, e.summary, e.categories_json, e.tags_json, e.content_type, e.image_desc,
                  e.link_title, e.link_summary,
                  (SELECT group_concat(tag, ' ') FROM user_tags WHERE tweet_pk = t.pk) AS utags
           FROM tweets t LEFT JOIN enrichment e ON e.tweet_pk = t.pk WHERE t.pk = ?""",
        (pk,),
    ).fetchone()
    if r is None:
        return
    body = "\n".join(filter(None, [r["text"], r["quoted_text"]]))
    author = " ".join(filter(None, [r["author_username"], r["author_name"], r["quoted_author"]]))
    urls = json.loads(r["urls_json"] or "[]")
    media = json.loads(r["media_json"] or "[]")
    extra = "\n".join(
        filter(
            None,
            [
                r["summary"],
                " ".join(json.loads(r["categories_json"] or "[]")),
                " ".join(json.loads(r["tags_json"] or "[]")),
                r["utags"],
                r["content_type"],
                r["image_desc"],
                r["link_title"],
                r["link_summary"],
                " ".join(filter(None, (u.get("expanded_url") for u in urls))),
                " ".join(filter(None, (u.get("title") for u in urls))),
                " ".join(filter(None, (m.get("alt_text") for m in media))),
            ],
        )
    )
    conn.execute("DELETE FROM fts WHERE rowid = ?", (pk,))
    conn.execute("INSERT INTO fts(rowid, body, author, extra) VALUES(?, ?, ?, ?)", (pk, body, author, extra))
