"""X API v2 client: OAuth 2.0 (Authorization Code + PKCE, confidential client)
and the bookmarks endpoint.

Token rotation is the classic way these integrations die: X issues a NEW
refresh token on every refresh and invalidates the old one. So:
  * refresh happens only under an exclusive file lock, re-reading the stored
    token after acquiring it (another process may have just refreshed);
  * the new pair is committed to SQLite before it is used for anything;
  * invalid_grant is surfaced as XAuthError -> job fails -> alert, with a
    clear "run `xbm x-login`" message instead of silent retries.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import sqlite3
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from .config import Settings
from .db import tx, utcnow
from .ops import file_lock

log = logging.getLogger("xbm.x")

AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
API = "https://api.x.com/2"
SCOPES = "tweet.read users.read bookmark.read like.read list.read follows.read offline.access"
STATE_TTL_S = 15 * 60
REFRESH_MARGIN_S = 10 * 60

FULL_PARAMS = {
    "tweet.fields": "created_at,author_id,entities,attachments,note_tweet,referenced_tweets,lang,conversation_id",
    "expansions": "author_id,attachments.media_keys,referenced_tweets.id,referenced_tweets.id.author_id",
    "media.fields": "url,preview_image_url,type,alt_text",
    "user.fields": "username,name",
}


class XAuthError(RuntimeError):
    """Needs a human: re-run `xbm x-login`."""


class XApiError(RuntimeError):
    pass


def _basic(settings: Settings) -> str:
    raw = f"{settings.x_client_id}:{settings.x_client_secret.get_secret_value()}".encode()
    return "Basic " + base64.b64encode(raw).decode()


# ---- authorization ------------------------------------------------------

SHORT_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i lookalikes


def start_auth(conn: sqlite3.Connection, settings: Settings) -> str:
    """Returns the full authorization URL; see start_auth_short for a short link."""
    return _start(conn, settings)[0]


def start_auth_short(conn: sqlite3.Connection, settings: Settings) -> tuple[str, str]:
    """(full_url, short_url). The short link redirects to the full URL for 15
    minutes; 31^10 codes makes guessing it within that window infeasible."""
    url, code = _start(conn, settings)
    return url, f"{settings.public_url}/x/go/{code}"


def _start(conn: sqlite3.Connection, settings: Settings) -> tuple[str, str]:
    if not settings.x_client_id:
        raise XAuthError("XBM_X_CLIENT_ID is not set")
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    now = int(time.time())
    code = "".join(secrets.choice(SHORT_ALPHABET) for _ in range(10))
    url = AUTHORIZE_URL + "?" + urlencode(
        {
            "response_type": "code",
            "client_id": settings.x_client_id,
            "redirect_uri": settings.x_redirect_uri,
            "scope": SCOPES,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    with tx(conn):
        conn.execute("DELETE FROM oauth_state WHERE created_at < ?", (now - STATE_TTL_S,))
        conn.execute(
            "INSERT INTO oauth_state(state, verifier, created_at, short_code, url) VALUES(?, ?, ?, ?, ?)",
            (state, verifier, now, code, url),
        )
    return url, code


def resolve_short(conn: sqlite3.Connection, code: str) -> str | None:
    row = conn.execute(
        "SELECT url FROM oauth_state WHERE short_code = ? AND created_at >= ?", (code, int(time.time()) - STATE_TTL_S)
    ).fetchone()
    return row["url"] if row else None


def complete_auth(conn: sqlite3.Connection, settings: Settings, code: str, state: str, *, client: httpx.Client | None = None) -> str:
    now = int(time.time())
    with tx(conn):
        row = conn.execute("SELECT verifier, created_at FROM oauth_state WHERE state = ?", (state,)).fetchone()
        conn.execute("DELETE FROM oauth_state WHERE state = ?", (state,))  # single use
    if row is None or now - row["created_at"] > STATE_TTL_S:
        raise XAuthError("unknown or expired state; start again with `xbm x-login`")
    c = client or httpx.Client(timeout=30)
    r = c.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.x_redirect_uri,
            "code_verifier": row["verifier"],
            "client_id": settings.x_client_id,
        },
        headers={"Authorization": _basic(settings)},
    )
    if r.status_code != 200:
        raise XAuthError(f"token exchange failed: HTTP {r.status_code} {r.text[:300]}")
    tok = r.json()
    me = c.get(f"{API}/users/me", headers={"Authorization": f"Bearer {tok['access_token']}"})
    if me.status_code != 200:
        raise XAuthError(f"users/me failed: HTTP {me.status_code} {me.text[:300]}")
    user = me.json()["data"]
    _save_tokens(conn, tok, user_id=user["id"], username=user["username"])
    log.info("X account connected: @%s", user["username"])
    return user["username"]


def _save_tokens(conn: sqlite3.Connection, tok: dict, *, user_id: str | None = None, username: str | None = None) -> None:
    expires_at = int(time.time()) + int(tok.get("expires_in", 7200))
    with tx(conn):
        conn.execute(
            """INSERT INTO oauth_tokens(provider, access_token, refresh_token, expires_at, scope, user_id, username, updated_at)
               VALUES('x', ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(provider) DO UPDATE SET
                 access_token = excluded.access_token,
                 refresh_token = COALESCE(excluded.refresh_token, oauth_tokens.refresh_token),
                 expires_at = excluded.expires_at,
                 scope = excluded.scope,
                 user_id = COALESCE(excluded.user_id, oauth_tokens.user_id),
                 username = COALESCE(excluded.username, oauth_tokens.username),
                 updated_at = excluded.updated_at""",
            (tok["access_token"], tok.get("refresh_token"), expires_at, tok.get("scope"), user_id, username, utcnow()),
        )


def token_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM oauth_tokens WHERE provider = 'x'").fetchone()


def access_token(conn: sqlite3.Connection, settings: Settings, *, force: bool = False, client: httpx.Client | None = None) -> tuple[str, str]:
    """Returns (access_token, user_id), refreshing if needed."""
    row = token_row(conn)
    if row is None:
        raise XAuthError("X account not connected; run `xbm x-login`")
    if not force and row["expires_at"] - REFRESH_MARGIN_S > time.time():
        return row["access_token"], row["user_id"]
    with file_lock(settings.lock_dir, "x-token", wait_s=120):
        row = token_row(conn)  # re-read: someone may have refreshed while we waited
        if not force and row["expires_at"] - REFRESH_MARGIN_S > time.time():
            return row["access_token"], row["user_id"]
        if not row["refresh_token"]:
            raise XAuthError("no refresh token stored; run `xbm x-login`")
        c = client or httpx.Client(timeout=30)
        last: Exception | None = None
        for attempt in range(4):
            try:
                r = c.post(
                    TOKEN_URL,
                    data={"grant_type": "refresh_token", "refresh_token": row["refresh_token"], "client_id": settings.x_client_id},
                    headers={"Authorization": _basic(settings)},
                )
            except httpx.TransportError as e:
                last = e
                time.sleep(2**attempt)
                continue
            if r.status_code == 200:
                tok = r.json()
                _save_tokens(conn, tok)
                log.info("X access token refreshed")
                return tok["access_token"], row["user_id"]
            if r.status_code in (400, 401):
                # invalid_grant: refresh token revoked/expired/already used
                raise XAuthError(f"X refresh rejected (HTTP {r.status_code}: {r.text[:200]}); run `xbm x-login`")
            last = XApiError(f"refresh HTTP {r.status_code}: {r.text[:200]}")
            time.sleep(2**attempt)
        raise XApiError(f"token refresh failed after retries: {last}")


# ---- bookmarks ----------------------------------------------------------

class XClient:
    def __init__(self, conn: sqlite3.Connection, settings: Settings, client: httpx.Client | None = None):
        self.conn, self.settings = conn, settings
        self.http = client or httpx.Client(timeout=httpx.Timeout(30, connect=10))
        self.requests = 0

    def bookmarks_page(self, *, max_results: int, pagination_token: str | None = None, full: bool = True) -> dict[str, Any]:
        return self.owned_page("bookmarks", max_results=max_results, pagination_token=pagination_token, full=full)

    def likes_page(self, *, max_results: int, pagination_token: str | None = None, full: bool = True) -> dict[str, Any]:
        # liked_tweets accepts 5..100
        return self.owned_page("liked_tweets", max_results=max(5, max_results), pagination_token=pagination_token, full=full)

    def owned_page(self, what: str, *, max_results: int, pagination_token: str | None = None, full: bool = True) -> dict[str, Any]:
        params: dict[str, Any] = {"max_results": max(1, min(100, max_results))}
        if full:
            params.update(FULL_PARAMS)
        if pagination_token:
            params["pagination_token"] = pagination_token
        forced = False
        for attempt in range(6):
            token, user_id = access_token(self.conn, self.settings, force=forced, client=self.http)
            try:
                r = self.http.get(f"{API}/users/{user_id}/{what}", params=params, headers={"Authorization": f"Bearer {token}"})
            except httpx.TransportError as e:
                log.warning("X transport error (%s), retrying", e)
                time.sleep(min(60, 2**attempt))
                continue
            self.requests += 1
            if r.status_code == 200:
                return r.json()
            if r.status_code == 401 and not forced:
                forced = True  # token revoked early; refresh once
                continue
            if r.status_code == 429:
                reset = int(r.headers.get("x-rate-limit-reset", time.time() + 60))
                wait = max(1, min(900, reset - int(time.time()) + 1))
                log.warning("X rate limited; sleeping %ss", wait)
                time.sleep(wait)
                continue
            if r.status_code == 402 or (r.status_code == 403 and "credit" in r.text.lower()):
                raise XApiError(f"X API credits exhausted or billing issue: HTTP {r.status_code} {r.text[:300]}")
            if r.status_code >= 500:
                time.sleep(min(60, 2**attempt))
                continue
            raise XApiError(f"{what} HTTP {r.status_code}: {r.text[:300]}")
        raise XApiError(f"{what} request failed after retries")
