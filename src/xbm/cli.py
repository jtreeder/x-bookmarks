"""`xbm` command line. Every scheduled job is a subcommand here, so what the
timers run is exactly what a human can run by hand to debug."""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sys
import time
from pathlib import Path

from .config import get_settings
from .db import open_db, tx
from .ops import LockBusy, file_lock, job, log, setup_logging


def _conn():
    return open_db(get_settings().db_path)


def cmd_cycle(a) -> int:
    """sync -> enrich -> embed. Steps are independent: a failed X sync must not
    stop enrichment/embedding of what we already have. The job is marked
    failed (-> alert) if any step failed."""
    s = get_settings()
    from . import embed, enrich, sync
    from .xapi import XAuthError

    try:
        with file_lock(s.lock_dir, "writer", wait_s=a.wait):
            c = _conn()
            with job(c, "cycle", s.hc_cycle_url) as detail:
                errors = []
                for name, fn in (
                    ("sync", lambda: sync.sync(c, s)),
                    ("likes", lambda: sync.sync(c, s, kind="like") if s.x_sync_likes else {"skipped": "disabled"}),
                    ("enrich", lambda: enrich.run(c, s)),
                    ("embed", lambda: embed.run(c, s)),
                ):
                    if name in a.skip:
                        continue
                    try:
                        detail[name] = fn()
                    except XAuthError as e:
                        errors.append(f"{name}: X auth needs attention: {e}")
                    except Exception as e:  # noqa: BLE001
                        log.exception("%s step failed", name)
                        errors.append(f"{name}: {type(e).__name__}: {e}")
                if errors:
                    raise RuntimeError("; ".join(errors))
                print(json.dumps(detail, indent=2, default=str))
    except LockBusy:
        log.info("another writer is running; skipping this cycle")
    return 0


def _simple_job(name: str, fn, hc: str = "", wait: float = 600) -> int:
    s = get_settings()
    with file_lock(s.lock_dir, "writer", wait_s=wait):
        c = _conn()
        with job(c, name, hc) as detail:
            detail.update(fn(c, s))
            print(json.dumps(detail, indent=2, default=str))
    return 0


def cmd_x_login(a) -> int:
    from .xapi import start_auth_short

    s = get_settings()
    url, short = start_auth_short(_conn(), s)
    print("Open this link in a browser signed in to X, and approve (valid 15 minutes):\n")
    print(f"    {short}\n")
    print(f"(full URL: {url})")
    print(f"\nX will redirect to {s.x_redirect_uri} which completes the connection.")
    return 0


def cmd_import(a) -> int:
    from . import backfill
    from .db import kv_set, utcnow

    s = get_settings()
    with file_lock(s.lock_dir, "writer", wait_s=600):
        c = _conn()
        data = sys.stdin.buffer.read() if a.file == "-" else Path(a.file).read_bytes()
        res = backfill.import_bytes(c, data)
        with tx(c):
            kv_set(c, "backfill_last", {"at": utcnow(), **res})
    print(json.dumps(res, indent=2))
    return 0


def cmd_import_token(a) -> int:
    token = secrets.token_urlsafe(24)
    c = _conn()
    with tx(c):
        c.execute("DELETE FROM import_tokens WHERE expires_at < ?", (int(time.time()),))
        c.execute("INSERT INTO import_tokens(token_hash, expires_at) VALUES(?, ?)",
                  (hashlib.sha256(token.encode()).hexdigest(), int(time.time() + a.hours * 3600)))
    print(f"Import token (valid {a.hours}h): {token}")
    print(f"Upload page: {get_settings().public_url}/import")
    return 0


def cmd_status(a) -> int:
    from .status import report

    r = report(_conn(), get_settings())
    if a.json:
        print(json.dumps(r, indent=2))
    else:
        print(f"{'HEALTHY' if r['healthy'] else 'NEEDS ATTENTION'}  bookmarks={r['bookmarks']}  "
              f"embedded={r['embedded']}  enrichment={r['enrichment']}  x={r['x_account']}")
        print(f"range: {r['oldest']} .. {r['newest']}")
        for name, j in r["jobs"].items():
            print(f"  {name:7s} last={j['last_run']} ok={j['last_ok']} success_age_h={j['last_success_age_h']}"
                  + (f" error={j['error']}" if j["error"] else ""))
        for p in r["problems"]:
            print(f"  ! {p}")
    return 0 if r["healthy"] else 2


def cmd_search(a) -> int:
    from . import search
    from .embed import Embedder

    s = get_settings()
    try:
        emb = Embedder.get(s)
    except Exception as e:  # noqa: BLE001
        print(f"(semantic search unavailable: {e})", file=sys.stderr)
        emb = None
    res = search.search(_conn(), " ".join(a.query), search.Filters(author=a.author, since=a.since, category=a.category),
                        limit=a.limit, embedder=emb)
    for r in res:
        print(f"{r.get('score', '')}  {r.get('author')}  {r['url']}\n    {r.get('summary') or r['text'][:160]}")
    return 0


def cmd_prefetch(a) -> int:
    from .embed import Embedder

    e = Embedder.get(get_settings())
    print(f"model ready: {get_settings().embed_model} dim={e.dim}")
    return 0


def cmd_doctor(a) -> int:
    """Checks every external dependency and prints what to fix."""
    import httpx

    s = get_settings()
    checks: list[tuple[str, bool, str]] = []
    checks.append(("data dir writable", s.data_dir.exists() and __import__("os").access(s.data_dir, 2), str(s.data_dir)))
    checks.append(("public url https", s.public_url.startswith("https://"), s.public_url))
    try:
        r = httpx.get(s.public_url + "/healthz", timeout=15)
        checks.append(("public /healthz reachable", r.status_code == 200, f"HTTP {r.status_code}"))
    except Exception as e:  # noqa: BLE001
        checks.append(("public /healthz reachable", False, str(e)[:120]))
    checks.append(("GitHub OAuth configured", bool(s.github_client_id and s.allowed_ids()), f"allowed ids: {sorted(s.allowed_ids())}"))
    checks.append(("X client configured", bool(s.x_client_id and s.x_client_secret.get_secret_value()), ""))
    c = _conn()
    tok = c.execute("SELECT username FROM oauth_tokens WHERE provider='x'").fetchone()
    checks.append(("X account connected", tok is not None, f"@{tok[0]}" if tok else "run: xbm x-login"))
    if s.anthropic_api_key.get_secret_value():
        try:
            import anthropic

            anthropic.Anthropic(api_key=s.anthropic_api_key.get_secret_value(), max_retries=1).models.retrieve(s.enrich_model)
            checks.append(("Anthropic key + model", True, s.enrich_model))
        except Exception as e:  # noqa: BLE001
            checks.append(("Anthropic key + model", False, str(e)[:160]))
    else:
        checks.append(("Anthropic key", False, "XBM_ANTHROPIC_API_KEY not set (enrichment disabled)"))
    checks.append(("embedding model cached", any(s.model_cache.glob("**/*.onnx")), str(s.model_cache)))
    checks.append(("Sheets mirror", bool(s.sheets_id and s.google_sa_file and Path(s.google_sa_file).exists()), "optional"))
    checks.append(("healthchecks configured", bool(s.hc_cycle_url), "optional but recommended"))
    width = max(len(n) for n, _, _ in checks)
    bad = 0
    for name, ok, info in checks:
        optional = "optional" in info
        bad += (not ok and not optional)
        print(f"{'OK ' if ok else ('-- ' if optional else 'FAIL')} {name:<{width}}  {info}")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    p = argparse.ArgumentParser(prog="xbm", description="X bookmarks indexer")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("cycle", help="sync + enrich + embed (what the hourly timer runs)")
    sp.add_argument("--skip", nargs="*", default=[], choices=["sync", "enrich", "embed"])
    sp.add_argument("--wait", type=float, default=0, help="seconds to wait for the writer lock")
    sp.set_defaults(fn=cmd_cycle)

    sub.add_parser("x-login", help="connect the X account (prints an authorization URL)").set_defaults(fn=cmd_x_login)

    sp = sub.add_parser("import", help="import a backfill capture file")
    sp.add_argument("file")
    sp.set_defaults(fn=cmd_import)

    sp = sub.add_parser("import-token", help="create a short-lived token for the /import upload page")
    sp.add_argument("--hours", type=float, default=24)
    sp.set_defaults(fn=cmd_import_token)

    sp = sub.add_parser("enrich", help="run enrichment now")
    sp.add_argument("--limit", type=int, default=None)
    sp.add_argument("--retry-failed", action="store_true", help="re-queue permanently failed items first")
    sp.add_argument("--budget", type=int, default=None, help="time budget in seconds (default from config; use a large value for backfill)")

    def _enrich(a):
        from . import enrich

        if a.retry_failed:
            c = _conn()
            with tx(c):
                c.execute("UPDATE enrichment SET status='pending', attempts=0, next_attempt_at=NULL WHERE status='failed'")
        def go(c, s):
            if a.budget:
                s = s.model_copy(update={"enrich_time_budget_s": a.budget})
            return enrich.run(c, s, limit=a.limit)

        return _simple_job("enrich", go, wait=5)

    sp.set_defaults(fn=_enrich)

    def _embed(a):
        from . import embed

        return _simple_job("embed", lambda c, s: embed.run(c, s))

    sub.add_parser("embed", help="compute missing/stale embeddings").set_defaults(fn=_embed)

    def _backup(a):
        from .maintenance import backup

        return _simple_job("backup", backup, get_settings().hc_backup_url)

    sub.add_parser("backup", help="consistent gzipped DB snapshot + rotation").set_defaults(fn=_backup)

    def _mirror(a):
        from .maintenance import mirror_sheet

        return _simple_job("mirror", mirror_sheet, get_settings().hc_mirror_url)

    sub.add_parser("mirror", help="rewrite the Google Sheet mirror").set_defaults(fn=_mirror)

    def _scout(a):
        from . import scout

        return _simple_job("scout", scout.run, get_settings().hc_scout_url)

    sub.add_parser("scout", help="daily X search for Bay Area events/people (budget-capped)").set_defaults(fn=_scout)

    def _scout_feed(a):
        from . import scout

        print(json.dumps(scout.feed(_conn(), get_settings(), days=a.days), indent=2))
        return 0

    sp = sub.add_parser("scout-feed", help="print the scout feed")
    sp.add_argument("--days", type=int, default=7)
    sp.set_defaults(fn=_scout_feed)

    def _demo(a):
        from . import demo

        return _simple_job("demo", lambda c, s: demo.run(c, s, budget_usd=a.budget))

    sp = sub.add_parser("demo", help="one-off budget-capped demo of five X API use cases")
    sp.add_argument("--budget", type=float, default=5.0)
    sp.set_defaults(fn=_demo)

    def _likes_backfill(a):
        from . import sync

        return _simple_job("likes-backfill", lambda c, s: sync.backfill_likes(c, s, a.pages))

    sp = sub.add_parser("likes-backfill", help="import older likes, N pages of 100 (~$0.5-1 per page)")
    sp.add_argument("--pages", type=int, default=1)
    sp.set_defaults(fn=_likes_backfill)

    def _people(a):
        from . import people

        if a.strategy == "content":
            return _simple_job("people", lambda c, s: people.run_content(c, s, budget_usd=a.budget,
                                                                         exclude=set(a.exclude.split(",")) if a.exclude else None))
        if a.strategy == "following":
            return _simple_job("people", lambda c, s: people.run_following(c, s, budget_usd=a.budget,
                                                                           max_following=a.max_following))
        return _simple_job("people", lambda c, s: people.run(c, s, budget_usd=a.budget, per_company=a.per_company))

    sp = sub.add_parser("people", help="find employees of tracked companies on X (budget-capped)")
    sp.add_argument("--strategy", choices=["content", "following", "search"], default="content")
    sp.add_argument("--exclude", default="", help="comma-separated handles to leave out")
    sp.add_argument("--max-following", type=int, default=400)
    sp.add_argument("--budget", type=float, default=2.0)
    sp.add_argument("--per-company", type=int, default=15)
    sp.set_defaults(fn=_people)

    sp = sub.add_parser("status", help="health summary (exit 2 if unhealthy)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("search", help="search from the shell")
    sp.add_argument("query", nargs="+")
    sp.add_argument("--author")
    sp.add_argument("--since")
    sp.add_argument("--category")
    sp.add_argument("--limit", type=int, default=10)
    sp.set_defaults(fn=cmd_search)

    sub.add_parser("prefetch-model", help="download the embedding model (install time)").set_defaults(fn=cmd_prefetch)
    sub.add_parser("doctor", help="check configuration and external dependencies").set_defaults(fn=cmd_doctor)
    sub.add_parser("init", help="create/migrate the database").set_defaults(fn=lambda a: (_conn(), print("ok"), 0)[2])

    a = p.parse_args(argv)
    return int(a.fn(a) or 0)


if __name__ == "__main__":
    sys.exit(main())
