"""Backups, Sheets mirror, integrity checks."""

from __future__ import annotations

import gzip
import json
import logging
import shutil
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from .config import Settings
from .db import connect

log = logging.getLogger("xbm.maint")


def backup(conn: sqlite3.Connection, settings: Settings) -> dict:
    """Online, consistent snapshot via the SQLite backup API (safe while the
    server and jobs are running), integrity-checked, gzipped, rotated."""
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    tmp = settings.backup_dir / f".xbm-{stamp}.sqlite3"
    dest = connect(tmp)
    try:
        conn.backup(dest)
        ok = dest.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"backup integrity_check failed: {ok}")
        n = dest.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
    finally:
        dest.close()
    final = settings.backup_dir / f"xbm-{stamp}.sqlite3.gz"
    with tmp.open("rb") as src, gzip.open(final.with_suffix(".gz.part"), "wb", compresslevel=6) as gz:
        shutil.copyfileobj(src, gz)
    final.with_suffix(".gz.part").rename(final)
    tmp.unlink(missing_ok=True)
    for leftover in settings.backup_dir.glob(".xbm-*.sqlite3*"):
        leftover.unlink(missing_ok=True)
    cutoff = time.time() - settings.backup_keep_days * 86400
    removed = 0
    backups = sorted(settings.backup_dir.glob("xbm-*.sqlite3.gz"))
    for p in backups[:-3]:  # always keep the newest three regardless of age
        if p.stat().st_mtime < cutoff:
            p.unlink()
            removed += 1
    return {"file": final.name, "bytes": final.stat().st_size, "bookmarks": n, "pruned": removed}


SHEET_COLUMNS = [
    "bookmarked", "posted", "author", "text", "summary", "categories", "tags",
    "content_type", "link_title", "link", "image_description", "tweet_url",
]


def _rows(conn: sqlite3.Connection) -> list[list[str]]:
    out = []
    for r in conn.execute(
        """SELECT t.id, t.author_username, t.text, t.created_at, t.urls_json, b.bookmarked_at_est,
                  e.summary, e.categories_json, e.tags_json, e.content_type, e.link_title, e.link_url, e.image_desc
           FROM tweets t JOIN bookmarks b ON b.tweet_pk = t.pk LEFT JOIN enrichment e ON e.tweet_pk = t.pk
           ORDER BY COALESCE(b.bookmarked_at_est, t.created_at) DESC"""
    ):
        urls = json.loads(r["urls_json"] or "[]")
        cell = lambda s, n=5000: (s or "")[:n]
        out.append([
            cell(r["bookmarked_at_est"]), cell(r["created_at"]), "@" + (r["author_username"] or "?"),
            cell(r["text"], 2000), cell(r["summary"], 1000),
            ", ".join(json.loads(r["categories_json"] or "[]")), ", ".join(json.loads(r["tags_json"] or "[]")),
            cell(r["content_type"]), cell(r["link_title"], 300),
            cell(r["link_url"] or (urls[0]["expanded_url"] if urls else ""), 1000),
            cell(r["image_desc"], 1000), f"https://x.com/{r['author_username'] or 'i'}/status/{r['id']}",
        ])
    return out


def mirror_sheet(conn: sqlite3.Connection, settings: Settings) -> dict:
    """Full rewrite into a fresh worksheet, then swap. A failure mid-write
    leaves the previous good tab untouched."""
    if not (settings.sheets_id and settings.google_sa_file and Path(settings.google_sa_file).exists()):
        return {"skipped": "sheets mirror not configured"}
    import gspread

    gc = gspread.service_account(filename=str(settings.google_sa_file))
    sh = gc.open_by_key(settings.sheets_id)
    rows = _rows(conn)
    tmp_title = f"_xbm_tmp_{int(time.time())}"
    for ws in sh.worksheets():  # clear debris from an earlier crashed run
        if ws.title.startswith("_xbm_tmp_"):
            sh.del_worksheet(ws)
    tmp = sh.add_worksheet(tmp_title, rows=max(len(rows) + 1, 2), cols=len(SHEET_COLUMNS))
    data = [SHEET_COLUMNS, *rows]
    for i in range(0, len(data), 2000):
        tmp.update(values=data[i : i + 2000], range_name=f"A{i + 1}", value_input_option="RAW")
    tmp.freeze(rows=1)
    old = next((ws for ws in sh.worksheets() if ws.title == "Bookmarks"), None)
    if old is not None:
        sh.del_worksheet(old)
    tmp.update_title("Bookmarks")
    sh.reorder_worksheets([tmp, *[w for w in sh.worksheets() if w.id != tmp.id]])
    return {"rows": len(rows)}
