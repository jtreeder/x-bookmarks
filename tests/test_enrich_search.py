import gzip
import json
import socket
import sqlite3
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from xbm import embed, enrich, safefetch, search
from xbm.maintenance import backup
from xbm.store import upsert_bookmarks

# ---- SSRF guard -------------------------------------------------------------

@pytest.mark.parametrize("ip", ["127.0.0.1", "192.168.0.1", "10.1.2.3", "169.254.169.254", "::1", "fd00::1", "::ffff:192.168.0.1"])
def test_safefetch_blocks_private(monkeypatch, ip):
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(fam, socket.SOCK_STREAM, 6, "", (ip, 80))])
    with safefetch.make_client() as c, pytest.raises(httpx.TransportError):
        safefetch.fetch(c, "http://evil.example/")


def test_safefetch_rejects_schemes_and_ports():
    with safefetch.make_client() as c:
        for u in ("file:///etc/passwd", "ftp://x.org/", "http://x.org:22/"):
            with pytest.raises(safefetch.BlockedDestination):
                safefetch.fetch(c, u)


def test_safefetch_revalidates_redirects(monkeypatch):
    """public host redirects to a LAN address -> blocked at the second hop."""
    def gai(host, *a, **k):
        ip = "93.184.216.34" if host == "public.example" else "192.168.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))]

    monkeypatch.setattr(socket, "getaddrinfo", gai)
    connected = []
    orig = safefetch.httpcore.SyncBackend.connect_tcp

    def fake_connect(self, host, port, *a, **k):
        connected.append(host)
        raise safefetch.httpcore.ConnectError("test stop")

    monkeypatch.setattr(safefetch.httpcore.SyncBackend, "connect_tcp", fake_connect)
    with safefetch.make_client() as c, pytest.raises(httpx.TransportError):
        safefetch.fetch(c, "http://public.example/")
    assert connected == ["93.184.216.34"]  # connected to the validated IP, not the name
    with safefetch.make_client() as c, pytest.raises(httpx.TransportError, match="non-public"):
        safefetch.fetch(c, "http://lan.example/")
    monkeypatch.setattr(safefetch.httpcore.SyncBackend, "connect_tcp", orig)


# ---- enrichment ---------------------------------------------------------------

class FakeMessages:
    def __init__(self, behavior):
        self.behavior, self.calls = behavior, []

    def create(self, **kw):
        self.calls.append(kw)
        b = self.behavior(kw)
        if isinstance(b, Exception):
            raise b
        return b


def _tool_msg(**over):
    inp = {"summary": "A flexible neural probe with 1024 electrodes.", "categories": ["Neurotech & BCI", "Bogus"],
           "tags": ["BCI", "neural probe", "electrodes"], "content_type": "paper", "image_description": "",
           "link_summary": "", **over}
    return SimpleNamespace(model="claude-haiku-5-5", content=[SimpleNamespace(type="tool_use", input=inp)])


def _api(behavior):
    return SimpleNamespace(messages=FakeMessages(behavior))


def _seed(conn, n=3):
    upsert_bookmarks(conn, [{"id": str(1000 + i), "text": f"post {i}", "author_username": "a"} for i in range(n)], source="backfill")


def test_enrich_success(conn, settings):
    _seed(conn, 3)
    api = _api(lambda kw: _tool_msg())
    res = enrich.run(conn, settings, api=api)
    assert res == {"done": 3, "errors": 0, "pending": 0}
    r = conn.execute("SELECT * FROM enrichment").fetchone()
    assert json.loads(r["categories_json"]) == ["Neurotech & BCI"]  # off-taxonomy label dropped
    assert json.loads(r["tags_json"]) == ["bci", "electrodes", "neural probe"]
    call = api.messages.calls[0]
    assert call["tool_choice"]["name"] == "record_bookmark" and call["model"] == settings.enrich_model
    assert conn.execute("SELECT COUNT(*) FROM fts WHERE fts MATCH 'electrodes'").fetchone()[0] == 3


def test_enrich_transient_backoff_then_fail(conn, settings):
    _seed(conn, 1)
    api = _api(lambda kw: ValueError("weird output"))
    enrich.run(conn, settings, api=api)
    r = conn.execute("SELECT status, attempts, next_attempt_at FROM enrichment").fetchone()
    assert (r["status"], r["attempts"]) == ("pending", 1) and r["next_attempt_at"]
    assert enrich.run(conn, settings, api=api)["done"] == 0  # not due yet -> no call
    conn.execute("UPDATE enrichment SET attempts = ?, next_attempt_at = NULL", (settings.enrich_max_attempts - 1,))
    enrich.run(conn, settings, api=api)
    assert conn.execute("SELECT status FROM enrichment").fetchone()[0] == "failed"


def test_enrich_fatal_aborts(conn, settings):
    _seed(conn, 5)
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.AuthenticationError("bad key", response=httpx.Response(401, request=req), body=None)
    with pytest.raises(enrich.FatalEnrichError):
        enrich.run(conn, settings, api=_api(lambda kw: err))
    # nothing marked failed because of an account-level problem
    assert conn.execute("SELECT COUNT(*) FROM enrichment WHERE attempts > 0").fetchone()[0] == 0


def test_enrich_skips_without_key(conn, settings, monkeypatch):
    monkeypatch.setattr(settings, "anthropic_api_key", type(settings.anthropic_api_key)(""))
    assert "skipped" in enrich.run(conn, settings)


def test_prompt_includes_link_and_quote():
    item = enrich.Item(1, "1", "a", "see this", "quoted words", "b", [], [{"alt_text": "plot of IV curve"}], 0)
    p = enrich.build_prompt(item, ("https://ex.org", "Title X", "body text"), 1)
    assert "quoted words" in p and "Title X" in p and "plot of IV curve" in p and "1 attached image" in p


# ---- embeddings + search -----------------------------------------------------

def _corpus(conn):
    upsert_bookmarks(conn, [
        {"id": "1", "text": "New flexible electrode array for BCI recording", "author_username": "neuro_lab",
         "bookmarked_at_est": "2026-11-20T00:00:00Z", "media": [{"type": "photo", "url": "https://pbs.twimg.com/media/a.jpg"}]},
        {"id": "2", "text": "Solid state battery cells hit 500 Wh/kg", "author_username": "energy_guy",
         "bookmarked_at_est": "2026-10-01T00:00:00Z"},
        {"id": "3", "text": "Great espresso grinder review", "author_username": "coffee",
         "bookmarked_at_est": "2026-12-05T00:00:00Z"},
    ], source="backfill")
    conn.execute("UPDATE enrichment SET status='done', categories_json='[\"Food & coffee\"]', content_type='article' "
                 "WHERE tweet_pk = (SELECT pk FROM tweets WHERE id='3')")


def test_embed_incremental_and_model_change(conn, settings, fake_embedder):
    _corpus(conn)
    assert embed.run(conn, settings, embedder=fake_embedder) == {"embedded": 3}
    assert embed.run(conn, settings, embedder=fake_embedder) == {"embedded": 0}  # idempotent
    conn.execute("UPDATE tweets SET text = text || ' updated' WHERE id = '2'")
    assert embed.run(conn, settings, embedder=fake_embedder) == {"embedded": 1}  # only the changed doc
    fake_embedder.dim = 32  # simulate switching models -> full rebuild
    fake_embedder.docs = lambda texts: [[1.0] + [0.0] * 31 for _ in texts]
    assert embed.run(conn, settings, embedder=fake_embedder) == {"embedded": 3}


def test_hybrid_search_and_filters(conn, settings, fake_embedder):
    _corpus(conn)
    embed.run(conn, settings, embedder=fake_embedder)
    # semantic-only match: 'brain implant' shares no keyword with doc 1
    res = search.search(conn, "brain implant", embedder=fake_embedder)
    assert res and res[0]["id"] == "1" and res[0]["matched_by"] == ["semantic"]
    # keyword + semantic agree -> both reasons
    res = search.search(conn, "battery", embedder=fake_embedder)
    assert res[0]["id"] == "2" and set(res[0]["matched_by"]) == {"keyword", "semantic"}
    # filters
    assert [r["id"] for r in search.search(conn, "", search.Filters(category="coffee"))] == ["3"]
    assert [r["id"] for r in search.search(conn, "", search.Filters(since="2026-11-01"))] == ["3", "1"]
    assert [r["id"] for r in search.search(conn, "electrode", search.Filters(author="@neuro_lab"), embedder=fake_embedder)] == ["1"]
    assert search.search(conn, "electrode", search.Filters(author="nobody"), embedder=fake_embedder) == []
    assert [r["id"] for r in search.search(conn, "", search.Filters(has_media=True))] == ["1"]
    # keyword-only fallback when no embedder
    assert search.search(conn, "espresso")[0]["id"] == "3"
    # hostile FTS syntax doesn't crash
    assert isinstance(search.search(conn, 'NEAR( "unterminated * OR AND'), list)


def test_get_by_url(conn):
    _corpus(conn)
    assert search.get(conn, "https://x.com/energy_guy/status/2?s=20")["author"] == "@energy_guy"
    assert search.get(conn, "nonsense") is None


# ---- backup -----------------------------------------------------------------

def test_backup_roundtrip(conn, settings, tmp_path):
    _corpus(conn)
    r = backup(conn, settings)
    assert r["bookmarks"] == 3
    raw = gzip.decompress((settings.backup_dir / r["file"]).read_bytes())
    p = tmp_path / "restored.sqlite3"
    p.write_bytes(raw)
    c = sqlite3.connect(p)
    assert c.execute("SELECT COUNT(*) FROM tweets").fetchone()[0] == 3
    assert not list(settings.backup_dir.glob(".xbm-*"))


# ---- real Anthropic SDK request/response path (mocked transport) ------------

def test_real_sdk_roundtrip(settings):
    import httpx2

    body = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "stop_reason": "tool_use",
            "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5},
            "content": [{"type": "tool_use", "id": "tu_1", "name": "record_bookmark",
                         "input": {"summary": "S", "categories": ["AI & ML"], "tags": ["Agents"], "content_type": "tool_or_repo",
                                   "image_description": "", "link_summary": ""}}]}
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        if len(sent) == 1:
            return httpx2.Response(401, json={"type": "error", "error": {"type": "authentication_error", "message": "bad key"}})
        return httpx2.Response(200, json=body)

    api = anthropic.Anthropic(api_key="sk-x", max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    item = enrich.Item(1, "1", "a", "hello", None, None, [], [], 0)
    with safefetch.make_client() as http:
        with pytest.raises(enrich.FatalEnrichError, match="Authentication"):
            enrich.analyze(api, settings, item, http)
        out = enrich.analyze(api, settings, item, http)
    assert out["categories"] == ["AI & ML"] and out["tags"] == ["agents"] and out["content_type"] == "tool_or_repo"
    assert sent[1]["tool_choice"] == {"type": "tool", "name": "record_bookmark"} and sent[1]["model"] == settings.enrich_model


def test_repair_leaked_tool_params():
    bad = {"summary": 'Real summary.</summary>\n<parameter name="categories">["Materials & microfabrication", "Science (other)"]',
           "categories": [], "tags": ["a"], "content_type": "paper"}
    out = enrich.repair_tool_input(bad)
    assert out["summary"] == "Real summary."
    assert out["categories"] == ["Materials & microfabrication", "Science (other)"]
    assert enrich.repair_tool_input({"summary": "clean"}) == {"summary": "clean"}


def test_clean_optional():
    assert enrich._clean_optional('">Empty string: no link provided.') is None
    assert enrich._clean_optional("None") is None and enrich._clean_optional("") is None
    assert enrich._clean_optional("A chart of IV curves") == "A chart of IV curves"
