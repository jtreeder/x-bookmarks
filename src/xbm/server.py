"""MCP server (Streamable HTTP) + three small public routes.

Exposure: Tailscale Funnel -> 127.0.0.1:8765. Public surface:
  /mcp                 MCP, OAuth-protected (GitHub sign-in, allowlisted user id)
  /.well-known/*, /authorize, /token, /register, /auth/callback   OAuth plumbing (FastMCP)
  /healthz             liveness, no data
  /x/callback          X OAuth redirect; useless without a state we issued <15 min ago
  /import              one-time backfill upload; needs a short-lived import token
"""

from __future__ import annotations

import hashlib
import html
import logging
import threading
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import anyio
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.auth.providers.github import GitHubProvider
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from . import backfill, search, status
from .config import Settings, get_settings
from .db import connect, kv_set, open_db, tx, utcnow
from .store import reindex_fts
from .xapi import XAuthError, complete_auth

log = logging.getLogger("xbm.server")


# ---- auth ---------------------------------------------------------------

class AllowlistVerifier(TokenVerifier):
    """Wraps the GitHub verifier: valid GitHub token AND numeric user id on the
    allowlist. Anyone else completing the OAuth dance just gets 401s."""

    def __init__(self, inner: TokenVerifier, allowed: set[str]):
        super().__init__(required_scopes=inner.required_scopes)
        self.inner, self.allowed = inner, allowed

    async def verify_token(self, token: str) -> AccessToken | None:
        res = await self.inner.verify_token(token)
        if res is None:
            return None
        if str(res.claims.get("sub")) not in self.allowed:
            log.warning("rejected GitHub user %s (id %s): not on allowlist", res.claims.get("login"), res.claims.get("sub"))
            return None
        return res


def build_auth(s: Settings) -> GitHubProvider | None:
    if not (s.github_client_id and s.github_client_secret.get_secret_value()):
        if s.public_url.startswith("https://"):
            raise RuntimeError("refusing to serve publicly without auth: set XBM_GITHUB_CLIENT_ID/SECRET")
        log.warning("MCP auth DISABLED (local-only dev mode)")
        return None
    if not s.allowed_ids():
        raise RuntimeError("XBM_ALLOWED_GITHUB_IDS is empty; refusing to start with auth that admits everyone")
    if len(s.jwt_signing_key.get_secret_value()) < 32:
        raise RuntimeError("XBM_JWT_SIGNING_KEY must be >= 32 chars (installer generates one)")
    provider = GitHubProvider(
        client_id=s.github_client_id,
        client_secret=s.github_client_secret.get_secret_value(),
        base_url=s.public_url,
        required_scopes=["read:user"],
        jwt_signing_key=s.jwt_signing_key.get_secret_value(),
        cache_ttl_seconds=600,  # don't hit api.github.com on every tool call
        allowed_client_redirect_uris=[
            "https://claude.ai/api/mcp/auth_callback",
            "https://claude.com/api/mcp/auth_callback",
            "http://localhost:*",
            "http://127.0.0.1:*",
        ],
        require_authorization_consent=True,
    )
    provider._token_validator = AllowlistVerifier(provider._token_validator, s.allowed_ids())  # type: ignore[attr-defined]
    return provider


# ---- app ----------------------------------------------------------------

_embedder = None
_embedder_lock = threading.Lock()


def _load_embedder(s: Settings) -> None:
    global _embedder
    try:
        from .embed import Embedder

        _embedder = Embedder.get(s)
        log.info("embedding model ready")
    except Exception as e:  # noqa: BLE001 - search degrades to keyword-only
        log.error("embedding model failed to load; keyword search only: %s", e)


class _LockedEmbedder:
    def query(self, text: str):
        with _embedder_lock:
            return _embedder.query(text)  # type: ignore[union-attr]


def _db():
    return connect(get_settings().db_path)


INSTRUCTIONS = """The user's saved X/Twitter bookmarks and liked posts (enriched with
summaries, categories, image descriptions and linked-page summaries; synced hourly).
Use search_bookmarks whenever the user half-remembers something they saw, liked or saved on X/Twitter
("that thread about...", "the chart of...", "a repo someone posted..."). Describe the
thing in natural language in `query`; add filters only when given (an author, a time window
like 'last month' -> since=YYYY-MM-DD). Try 2-3 phrasings before concluding it isn't there.
Always include the x.com url of each match."""


def create_app():
    s = get_settings()
    conn = open_db(s.db_path)  # run migrations once at startup
    conn.close()

    @asynccontextmanager
    async def lifespan(_app):
        threading.Thread(target=_load_embedder, args=(s,), daemon=True).start()
        yield

    mcp = FastMCP("x-bookmarks", instructions=INSTRUCTIONS, auth=build_auth(s), lifespan=lifespan)
    ro = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @mcp.tool(annotations=ro)
    def search_bookmarks(
        query: Annotated[str, Field(description="What he remembers, in natural language. May be empty if only filters are used.")] = "",
        author: Annotated[str | None, Field(description="X handle (with or without @) or display name")] = None,
        category: Annotated[str | None, Field(description="Category name or part of it; see list_categories")] = None,
        tag: Annotated[str | None, Field(description="Exact tag")] = None,
        since: Annotated[str | None, Field(description="ISO date YYYY-MM-DD (bookmark time, approx.)")] = None,
        until: Annotated[str | None, Field(description="ISO date YYYY-MM-DD")] = None,
        content_type: Annotated[
            Literal["paper", "tool_or_repo", "product", "article", "thread_or_opinion", "news", "tutorial",
                    "dataset", "job", "event", "video", "announcement", "meme_or_humor", "other"] | None,
            Field(description="Kind of content"),
        ] = None,
        has_images: Annotated[bool | None, Field(description="Only posts with (true) / without (false) images")] = None,
        source: Annotated[Literal["bookmark", "like"] | None,
                          Field(description="Only bookmarks or only likes; omit to search both")] = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> dict:
        """Hybrid keyword + semantic search over the user's X bookmarks and likes. Results are
        ranked; each has the x.com url, author, summary, categories, any linked page, and
        saved_as (bookmark and/or like)."""
        c = _db()
        try:
            f = search.Filters(category=category, author=author, since=since, until=until,
                               content_type=content_type, has_media=has_images, tag=tag, source=source)
            res = search.search(c, query, f, limit=limit, embedder=_LockedEmbedder() if _embedder else None)
            return {"count": len(res), "semantic": _embedder is not None, "results": res}
        finally:
            c.close()

    @mcp.tool(annotations=ro)
    def get_bookmark(tweet: Annotated[str, Field(description="Tweet id or x.com/twitter.com status URL")]) -> dict:
        """Full detail for one bookmark: complete text, quoted post, image description,
        linked-page summary, all links."""
        c = _db()
        try:
            return search.get(c, tweet) or {"error": "not found among bookmarks or likes"}
        finally:
            c.close()

    @mcp.tool(annotations=ro)
    def recent_bookmarks(
        limit: Annotated[int, Field(ge=1, le=50)] = 15,
        category: str | None = None,
        source: Literal["bookmark", "like"] | None = None,
    ) -> dict:
        """Most recently bookmarked or liked posts, newest first (optionally one category or source)."""
        c = _db()
        try:
            return {"results": search.search(c, "", search.Filters(category=category, source=source), limit=limit)}
        finally:
            c.close()

    @mcp.tool(annotations=ro)
    def list_categories() -> dict:
        """Categories with bookmark counts."""
        c = _db()
        try:
            return {"categories": search.categories(c)}
        finally:
            c.close()

    @mcp.tool(annotations=ro)
    def bookmarks_status() -> dict:
        """Health of the bookmark index: counts, last sync, problems needing attention."""
        c = _db()
        try:
            return status.report(c, get_settings())
        finally:
            c.close()

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
    def tag_bookmark(
        tweet: Annotated[str, Field(description="Tweet id or status URL")],
        add: Annotated[list[str], Field(description="Tags to add")] = [],  # noqa: B006
        remove: Annotated[list[str], Field(description="Tags to remove")] = [],  # noqa: B006
    ) -> dict:
        """Add/remove the user's own tags on a bookmark (local index only; X is untouched)."""
        c = _db()
        try:
            hit = search.get(c, tweet)
            if not hit:
                return {"error": "not found among bookmarks"}
            pk = c.execute("SELECT pk FROM tweets WHERE id = ?", (hit["id"],)).fetchone()[0]
            c.isolation_level = None
            with tx(c):
                for t in add:
                    if t.strip():
                        c.execute("INSERT OR IGNORE INTO user_tags(tweet_pk, tag) VALUES(?, ?)", (pk, t.strip().lower()[:40]))
                for t in remove:
                    c.execute("DELETE FROM user_tags WHERE tweet_pk = ? AND tag = ?", (pk, t.strip().lower()))
                reindex_fts(c, pk)
            return search.get(c, hit["id"]) or {}
        finally:
            c.close()

    @mcp.tool(annotations=ro)
    def scout_feed(
        days: Annotated[int, Field(ge=1, le=60, description="Look back this many days")] = 7,
        min_score: Annotated[int, Field(ge=0, le=10)] = 7,
    ) -> dict:
        """Bay Area events, groups, people and opportunities found by the daily X scout,
        scored for relevance to the user's career. Events include date/venue/link when the post had them."""
        from . import scout

        c = _db()
        try:
            return scout.feed(c, get_settings(), min_score=min_score, days=days)
        finally:
            c.close()

    @mcp.tool(annotations=ro)
    def demo_report() -> dict:
        """Results of the last X API use-case demo (likes index, account follow, BCI competitor
        feed, lab-equipment leads, demand signals): picks, signal ratio, honest verdict, X cost."""
        from . import demo

        c = _db()
        try:
            return demo.report(c)
        finally:
            c.close()

    # ---- public routes ---------------------------------------------------

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> Response:
        try:
            c = _db()
            c.execute("SELECT 1").fetchone()
            c.close()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False}, status_code=503)
        return JSONResponse({"ok": True})

    def page(title: str, body: str, code: int = 200) -> HTMLResponse:
        return HTMLResponse(
            f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>{html.escape(title)}</title><body style='font:16px system-ui;max-width:40rem;margin:3rem auto;padding:0 1rem'>"
            f"<h2>{html.escape(title)}</h2>{body}</body>",
            status_code=code,
            headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
                     "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"},
        )

    @mcp.custom_route("/x/go/{code}", methods=["GET"])
    async def x_go(req: Request) -> Response:
        from starlette.responses import RedirectResponse

        from .xapi import resolve_short

        c = _db()
        try:
            url = resolve_short(c, str(req.path_params.get("code", ""))[:32])
        finally:
            c.close()
        if not url:
            return page("Link expired", "<p>This sign-in link has expired. Run <code>xbm x-login</code> again.</p>", 404)
        return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @mcp.custom_route("/x/callback", methods=["GET"])
    async def x_callback(req: Request) -> Response:
        q = req.query_params
        if q.get("error"):
            return page("X authorization cancelled", f"<p>{html.escape(q.get('error', ''))}</p>", 400)
        code, state = q.get("code"), q.get("state")
        if not code or not state:
            return page("Bad request", "<p>Missing code/state.</p>", 400)

        def _do():
            c = open_db(get_settings().db_path)
            try:
                return complete_auth(c, get_settings(), code, state)
            finally:
                c.close()

        try:
            username = await anyio.to_thread.run_sync(_do)
        except XAuthError as e:
            return page("X authorization failed", f"<p>{html.escape(str(e))}</p>", 400)
        return page("Connected", f"<p>Bookmarks for <b>@{html.escape(username)}</b> will now sync automatically. You can close this tab.</p>")

    @mcp.custom_route("/scout/feed", methods=["GET"])
    async def scout_feed_route(req: Request) -> Response:
        """Read-only JSON for the cloud event radar, which can't hold OAuth
        tokens. Protected by a 256-bit capability key; constant-time compare."""
        import hmac

        from . import scout

        want = get_settings().scout_feed_key.get_secret_value()
        got = req.query_params.get("key", "")
        if len(want) < 32 or not hmac.compare_digest(got.encode(), want.encode()):
            return JSONResponse({"error": "not found"}, status_code=404)
        days = max(1, min(30, int(req.query_params.get("days", "3") or 3)))
        c = _db()
        try:
            body = scout.feed(c, get_settings(), days=days)
        finally:
            c.close()
        return JSONResponse(body, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})

    fails: list[float] = []

    def _token_ok(token: str) -> bool:
        now = time.time()
        fails[:] = [t for t in fails if now - t < 3600]
        if len(fails) >= 20:
            return False
        h = hashlib.sha256(token.encode()).hexdigest()
        c = _db()
        try:
            ok = c.execute("SELECT 1 FROM import_tokens WHERE token_hash = ? AND expires_at > ?", (h, int(now))).fetchone()
        finally:
            c.close()
        if not ok:
            fails.append(now)
        return bool(ok)

    FORM = (
        "<p>Upload the file saved by the capture script (or another exporter's JSON/CSV).</p>"
        "<form method=post enctype=multipart/form-data>"
        "<p><label>Import token<br><input name=token type=password required style='width:100%'></label></p>"
        "<p><input name=file type=file required accept='.json,.csv,application/json,text/csv'></p>"
        "<p><button>Import</button></p></form>"
    )

    @mcp.custom_route("/import", methods=["GET", "POST"])
    async def import_page(req: Request) -> Response:
        if req.method == "GET":
            return page("Import X bookmarks", FORM)
        form = await req.form(max_files=1, max_fields=4, max_part_size=backfill.MAX_IMPORT_BYTES)
        token = str(form.get("token") or "")
        if not _token_ok(token):
            return page("Import refused", "<p>Invalid or expired import token. Create one with <code>xbm import-token</code>.</p>", 403)
        up = form.get("file")
        if up is None or isinstance(up, str):
            return page("Import failed", "<p>No file.</p>", 400)
        data = await up.read()

        def _do():
            c = open_db(get_settings().db_path)
            try:
                res = backfill.import_bytes(c, data)
                with tx(c):
                    kv_set(c, "backfill_last", {"at": utcnow(), **res})
                return res
            finally:
                c.close()

        try:
            res = await anyio.to_thread.run_sync(_do)
        except Exception as e:
            log.exception("import failed")
            return page("Import failed", f"<p>{html.escape(type(e).__name__)}: {html.escape(str(e)[:300])}</p>", 400)
        return page(
            "Imported",
            f"<p>Format: {res['format']}. Parsed {res['parsed']}, new {res['new']}, already had {res['updated']}.</p>"
            "<p>Enrichment and embeddings run on the next scheduled cycle (or run <code>xbm cycle</code>).</p>",
        )

    return mcp


def main() -> None:
    import uvicorn

    from .ops import setup_logging

    setup_logging()
    s = get_settings()
    app = create_app().http_app(path="/mcp")
    uvicorn.run(app, host=s.bind_host, port=s.bind_port, proxy_headers=True, forwarded_allow_ips="127.0.0.1",
                log_level="warning", timeout_graceful_shutdown=10)


if __name__ == "__main__":
    main()
