import asyncio
import json
import time

import pytest
from conftest import gql_page, gql_tweet
from fastmcp import Client
from fastmcp.server.auth import AccessToken, TokenVerifier
from starlette.testclient import TestClient

from xbm import config, server
from xbm.cli import main as cli
from xbm.db import open_db
from xbm.store import upsert_bookmarks


@pytest.fixture
def app_mcp(settings, monkeypatch):
    monkeypatch.setattr(server, "_load_embedder", lambda s: None)  # keyword-only in tests
    return server.create_app()


def _call(mcp, tool, **args):
    async def go():
        async with Client(mcp) as c:
            r = await c.call_tool(tool, args)
            return r.data if r.data is not None else json.loads(r.content[0].text)
    return asyncio.run(go())


def test_tools_end_to_end(app_mcp, settings):
    c = open_db(settings.db_path)
    upsert_bookmarks(c, [{"id": "777", "text": "thin film encapsulation with parylene", "author_username": "mat"}], source="backfill")
    out = _call(app_mcp, "search_bookmarks", query="parylene encapsulation")
    assert out["count"] == 1 and out["results"][0]["url"] == "https://x.com/mat/status/777"
    assert _call(app_mcp, "get_bookmark", tweet="https://x.com/mat/status/777")["text"].startswith("thin film")
    tagged = _call(app_mcp, "tag_bookmark", tweet="777", add=["To-Read"])
    assert "to-read" in tagged["tags"]
    assert _call(app_mcp, "search_bookmarks", tag="to-read")["count"] == 1
    st = _call(app_mcp, "bookmarks_status")
    assert st["bookmarks"] == 1 and any("X account not connected" in p for p in st["problems"])
    async def tools():
        async with Client(app_mcp) as cl:
            return {t.name: t for t in await cl.list_tools()}
    ts = asyncio.run(tools())
    assert ts["search_bookmarks"].annotations.read_only_hint is True
    assert ts["tag_bookmark"].annotations.destructive_hint is False


def test_import_route_requires_token(app_mcp, settings, capsys):
    http = TestClient(app_mcp.http_app(path="/mcp"))
    assert http.get("/healthz").json() == {"ok": True}
    payload = json.dumps({"responses": [gql_page([("42", "1", gql_tweet("42", "hello import"))])]}).encode()
    r = http.post("/import", data={"token": "wrong"}, files={"file": ("b.json", payload, "application/json")})
    assert r.status_code == 403
    cli(["import-token", "--hours", "1"])
    token = capsys.readouterr().out.split("): ")[1].split()[0]
    r = http.post("/import", data={"token": token}, files={"file": ("b.json", payload, "application/json")})
    assert r.status_code == 200 and "new 1" in r.text
    assert "default-src 'none'" in r.headers["content-security-policy"]
    c = open_db(settings.db_path)
    c.execute("UPDATE import_tokens SET expires_at = ?", (int(time.time()) - 1,))
    r = http.post("/import", data={"token": token}, files={"file": ("b.json", payload, "application/json")})
    assert r.status_code == 403  # expired


def test_x_callback_rejects_unknown_state(app_mcp):
    http = TestClient(app_mcp.http_app(path="/mcp"))
    r = http.get("/x/callback", params={"code": "c", "state": "forged"})
    assert r.status_code == 400 and "expired state" in r.text


def test_refuses_public_without_auth(settings, monkeypatch):
    monkeypatch.setattr(settings, "public_url", "https://xbm.example.ts.net")
    with pytest.raises(RuntimeError, match="without auth"):
        server.build_auth(settings)
    monkeypatch.setattr(settings, "github_client_id", "gh")
    monkeypatch.setattr(settings, "github_client_secret", type(settings.github_client_secret)("s"))
    with pytest.raises(RuntimeError, match="ALLOWED_GITHUB_IDS"):
        server.build_auth(settings)
    monkeypatch.setattr(settings, "allowed_github_ids", "12345")
    with pytest.raises(RuntimeError, match="JWT"):
        server.build_auth(settings)
    monkeypatch.setattr(settings, "jwt_signing_key", type(settings.jwt_signing_key)("k" * 48))
    prov = server.build_auth(settings)
    assert isinstance(prov._token_validator, server.AllowlistVerifier)


def test_mcp_endpoint_demands_oauth(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("XBM_PUBLIC_URL", "https://xbm.example.ts.net")
    monkeypatch.setenv("XBM_GITHUB_CLIENT_ID", "gh")
    monkeypatch.setenv("XBM_GITHUB_CLIENT_SECRET", "ghs")
    monkeypatch.setenv("XBM_ALLOWED_GITHUB_IDS", "12345")
    monkeypatch.setenv("XBM_JWT_SIGNING_KEY", "k" * 48)
    monkeypatch.setenv("FASTMCP_HOME", str(tmp_path / "fm"))
    monkeypatch.setattr(server, "_load_embedder", lambda s: None)
    config.get_settings.cache_clear()
    http = TestClient(server.create_app().http_app(path="/mcp"))
    r = http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                  headers={"accept": "application/json, text/event-stream"})
    assert r.status_code == 401 and "resource_metadata" in r.headers.get("www-authenticate", "")
    meta = http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"].rstrip("/") == "https://xbm.example.ts.net/mcp"
    asm = http.get("/.well-known/oauth-authorization-server").json()
    assert "S256" in asm["code_challenge_methods_supported"] and asm.get("registration_endpoint")
    assert http.get("/healthz").status_code == 200  # public routes stay public


def test_allowlist_verifier():
    class Inner(TokenVerifier):
        async def verify_token(self, token):
            return AccessToken(token=token, client_id="x", scopes=[], claims={"sub": token, "login": "u" + token})

    v = server.AllowlistVerifier(Inner(), {"111"})
    assert asyncio.run(v.verify_token("111")) is not None
    assert asyncio.run(v.verify_token("222")) is None


def test_cycle_marks_failure_but_runs_other_steps(settings, monkeypatch):
    """No X token -> sync step fails, enrich/embed still run, job recorded failed."""
    from xbm import embed, enrich

    ran = []
    monkeypatch.setattr(enrich, "run", lambda c, s: ran.append("enrich") or {"done": 0})
    monkeypatch.setattr(embed, "run", lambda c, s: ran.append("embed") or {"embedded": 0})
    with pytest.raises(RuntimeError, match="X auth needs attention"):
        cli(["cycle"])
    assert ran == ["enrich", "embed"]
    c = open_db(settings.db_path)
    row = c.execute("SELECT ok, detail FROM job_runs WHERE job='cycle'").fetchone()
    assert row["ok"] == 0 and "x-login" in row["detail"]


def test_x_short_link(app_mcp, settings):
    from xbm import xapi

    c = open_db(settings.db_path)
    full, short = xapi.start_auth_short(c, settings)
    code = short.rsplit("/", 1)[1]
    assert len(code) == 10 and not set(code) & set("0o1li")
    http = TestClient(app_mcp.http_app(path="/mcp"), follow_redirects=False)
    r = http.get(f"/x/go/{code}")
    assert r.status_code == 302 and r.headers["location"] == full
    assert http.get("/x/go/nonexistent").status_code == 404
    c.execute("UPDATE oauth_state SET created_at = 0")
    assert http.get(f"/x/go/{code}").status_code == 404  # expired
