"""One place that answers "is it healthy?" - used by the CLI, the MCP status
tool, and /healthz."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime

from .config import Settings
from .db import kv_get


def _age_h(ts: str | None) -> float | None:
    if not ts:
        return None
    dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return round((datetime.now(UTC) - dt).total_seconds() / 3600, 1)


def report(conn: sqlite3.Connection, settings: Settings) -> dict:
    one = lambda q, *a: conn.execute(q, a).fetchone()[0]
    total = one("SELECT COUNT(*) FROM bookmarks")
    likes = one("SELECT COUNT(*) FROM likes")
    indexed = one("SELECT COUNT(*) FROM saved")
    enr = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM enrichment GROUP BY status")}
    embedded = one("SELECT COUNT(*) FROM embed_meta")
    jobs = {}
    for name in ("cycle", "mirror", "backup"):
        last = conn.execute("SELECT * FROM job_runs WHERE job = ? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
        last_ok = conn.execute("SELECT finished_at FROM job_runs WHERE job = ? AND ok = 1 ORDER BY id DESC LIMIT 1", (name,)).fetchone()
        if last:
            jobs[name] = {
                "last_run": last["started_at"],
                "last_ok": bool(last["ok"]) if last["ok"] is not None else None,
                "last_success_age_h": _age_h(last_ok[0]) if last_ok else None,
                "error": (json.loads(last["detail"] or "{}") or {}).get("error"),
            }
    tok = conn.execute("SELECT username, expires_at, updated_at FROM oauth_tokens WHERE provider='x'").fetchone()
    newest = one("SELECT MAX(COALESCE(b.bookmarked_at_est, t.created_at)) FROM bookmarks b JOIN tweets t ON t.pk=b.tweet_pk")
    oldest = one("SELECT MIN(COALESCE(b.bookmarked_at_est, t.created_at)) FROM bookmarks b JOIN tweets t ON t.pk=b.tweet_pk")

    problems = []
    if tok is None:
        problems.append("X account not connected (run: xbm x-login)")
    cyc = jobs.get("cycle")
    if cyc and cyc["last_ok"] is False:
        problems.append(f"last sync failed: {cyc['error']}")
    if cyc:
        age = cyc["last_success_age_h"]
        if age is None or age > 6:
            problems.append("no successful sync yet" if age is None else f"no successful sync for {age}h")
    if enr.get("failed"):
        problems.append(f"{enr['failed']} bookmark(s) failed enrichment permanently (still keyword-searchable)")
    if indexed and embedded < indexed * 0.95:
        problems.append(f"only {embedded}/{indexed} embedded")
    return {
        "healthy": not [p for p in problems if "permanently" not in p],
        "problems": problems,
        "bookmarks": total,
        "likes": likes,
        "oldest": oldest,
        "newest": newest,
        "enrichment": {"done": enr.get("done", 0), "pending": enr.get("pending", 0), "failed": enr.get("failed", 0)},
        "embedded": embedded,
        "x_account": f"@{tok['username']}" if tok else None,
        "x_token_refreshed": tok["updated_at"] if tok else None,
        "backfill_imported": kv_get(conn, "backfill_last"),
        "jobs": jobs,
        "checked_at": datetime.fromtimestamp(time.time(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
