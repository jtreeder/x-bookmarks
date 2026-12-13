import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx

from xbm import sync, xapi
from xbm.store import upsert_bookmarks

BM = "https://api.x.com/2/users/U1/bookmarks"


def _seed_token(conn, *, expires_in=7200, refresh="r0"):
    xapi._save_tokens(conn, {"access_token": "a0", "refresh_token": refresh, "expires_in": expires_in}, user_id="U1", username="jt")


def _page(ids, next_token=None):
    return {
        "data": [{"id": i, "text": f"t{i}", "author_id": "u"} for i in ids],
        "includes": {"users": [{"id": "u", "username": "someone", "name": "S"}]},
        "meta": {"result_count": len(ids), **({"next_token": next_token} if next_token else {})},
    }


@respx.mock
def test_full_auth_flow(conn, settings):
    url = xapi.start_auth(conn, settings)
    q = parse_qs(urlsplit(url).query)
    assert q["code_challenge_method"] == ["S256"] and q["redirect_uri"] == ["http://localhost:8765/x/callback"]
    assert "offline.access" in q["scope"][0]
    tok = respx.post(xapi.TOKEN_URL).respond(200, json={"access_token": "A", "refresh_token": "R", "expires_in": 7200, "scope": "x"})
    respx.get("https://api.x.com/2/users/me").respond(200, json={"data": {"id": "U1", "username": "jt"}})
    assert xapi.complete_auth(conn, settings, "code123", q["state"][0]) == "jt"
    body = parse_qs(tok.calls.last.request.content.decode())
    assert body["code_verifier"][0] and tok.calls.last.request.headers["authorization"].startswith("Basic ")
    # state is single-use
    with pytest.raises(xapi.XAuthError):
        xapi.complete_auth(conn, settings, "code123", q["state"][0])


@respx.mock
def test_refresh_rotates_and_persists(conn, settings):
    _seed_token(conn, expires_in=10)  # inside refresh margin
    route = respx.post(xapi.TOKEN_URL).respond(200, json={"access_token": "a1", "refresh_token": "r1", "expires_in": 7200})
    tok, uid = xapi.access_token(conn, settings)
    assert (tok, uid) == ("a1", "U1")
    assert parse_qs(route.calls.last.request.content.decode())["refresh_token"] == ["r0"]
    row = xapi.token_row(conn)
    assert row["refresh_token"] == "r1" and row["expires_at"] > time.time() + 7000
    # fresh token -> no further refresh
    xapi.access_token(conn, settings)
    assert route.call_count == 1


@respx.mock
def test_concurrent_refresh_only_once(settings):
    """Two processes racing must not both spend the rotating refresh token."""
    from xbm.db import open_db

    c0 = open_db(settings.db_path)
    _seed_token(c0, expires_in=10)
    calls = []

    def handler(request):
        calls.append(parse_qs(request.content.decode())["refresh_token"][0])
        time.sleep(0.3)
        return httpx.Response(200, json={"access_token": "a1", "refresh_token": "r1", "expires_in": 7200})

    respx.post(xapi.TOKEN_URL).mock(side_effect=handler)
    results = []

    def worker():
        c = open_db(settings.db_path)
        results.append(xapi.access_token(c, settings)[0])

    ts = [threading.Thread(target=worker) for _ in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert calls == ["r0"] and results == ["a1", "a1", "a1"]


@respx.mock
def test_invalid_grant_needs_human(conn, settings):
    _seed_token(conn, expires_in=10)
    respx.post(xapi.TOKEN_URL).respond(400, json={"error": "invalid_request", "error_description": "Value passed for the token was invalid."})
    with pytest.raises(xapi.XAuthError, match="x-login"):
        xapi.access_token(conn, settings)


@respx.mock
def test_401_forces_one_refresh_then_retries(conn, settings, monkeypatch):
    _seed_token(conn)
    respx.post(xapi.TOKEN_URL).respond(200, json={"access_token": "a1", "refresh_token": "r1", "expires_in": 7200})
    bm = respx.get(BM).mock(side_effect=[httpx.Response(401, json={}), httpx.Response(200, json=_page(["1"]))])
    out = xapi.XClient(conn, settings).bookmarks_page(max_results=5, full=False)
    assert out["data"][0]["id"] == "1"
    assert bm.calls[0].request.headers["authorization"] == "Bearer a0"
    assert bm.calls[1].request.headers["authorization"] == "Bearer a1"


@respx.mock
def test_429_waits_for_reset(conn, settings, monkeypatch):
    _seed_token(conn)
    slept = []
    monkeypatch.setattr(xapi.time, "sleep", lambda s: slept.append(s))
    reset = str(int(time.time()) + 3)
    respx.get(BM).mock(side_effect=[httpx.Response(429, headers={"x-rate-limit-reset": reset}), httpx.Response(200, json=_page(["1"]))])
    xapi.XClient(conn, settings).bookmarks_page(max_results=5)
    assert slept and 1 <= slept[0] <= 5


@respx.mock
def test_credits_exhausted_is_loud(conn, settings):
    _seed_token(conn)
    respx.get(BM).respond(402, json={"title": "CreditsDepleted"})
    with pytest.raises(xapi.XApiError, match="credits"):
        xapi.XClient(conn, settings).bookmarks_page(max_results=5)


@respx.mock
def test_sync_probe_short_circuits(conn, settings):
    _seed_token(conn)
    upsert_bookmarks(conn, [{"id": i, "text": "x"} for i in ("5", "4", "3", "2", "1")], source="backfill")
    route = respx.get(BM).respond(200, json=_page(["5", "4", "3", "2", "1"]))
    res = sync.sync(conn, settings)
    assert res["new"] == 0 and route.call_count == 1
    req = route.calls.last.request
    assert "expansions" not in str(req.url) and "max_results=5" in str(req.url)


@respx.mock
def test_sync_pages_until_known(conn, settings):
    _seed_token(conn)
    upsert_bookmarks(conn, [{"id": "50", "text": "old"}], source="backfill")
    pages = [
        httpx.Response(200, json=_page(["103", "102", "101", "100", "99"])),          # probe
        httpx.Response(200, json=_page([str(i) for i in range(103, 53, -1)], "n2")),  # page 1: all new
        httpx.Response(200, json=_page(["53", "52", "51", "50", "49"], "n3")),        # page 2: hits known '50'
    ]
    route = respx.get(BM).mock(side_effect=pages)
    res = sync.sync(conn, settings)
    assert res["new"] == 54 and route.call_count == 3  # 50 + {53,52,51,49}; never fetched n3
    assert "pagination_token=n2" in str(route.calls[2].request.url)
    assert conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0] == 55  # 54 new + pre-existing 50
    row = conn.execute("SELECT b.bookmarked_at_est FROM bookmarks b JOIN tweets t ON t.pk=b.tweet_pk WHERE t.id='103'").fetchone()
    assert row[0] is not None  # api-sourced bookmarks get first-seen time


@respx.mock
def test_initial_sync_does_not_stamp_today(conn, settings):
    _seed_token(conn)
    respx.get(BM).mock(side_effect=[httpx.Response(200, json=_page(["2", "1"])), httpx.Response(200, json=_page(["2", "1"]))])
    sync.sync(conn, settings)
    assert conn.execute("SELECT COUNT(*) FROM bookmarks WHERE bookmarked_at_est IS NOT NULL").fetchone()[0] == 0
    # a later sync stamps genuinely new bookmarks
    respx.get(BM).mock(side_effect=[httpx.Response(200, json=_page(["3", "2"])), httpx.Response(200, json=_page(["3", "2"]))])
    sync.sync(conn, settings)
    row = conn.execute("SELECT b.bookmarked_at_est FROM bookmarks b JOIN tweets t ON t.pk=b.tweet_pk WHERE t.id='3'").fetchone()
    assert row[0] is not None


LK = "https://api.x.com/2/users/U1/liked_tweets"


@respx.mock
def test_likes_initial_import_capped_then_backfill_resumes(conn, settings):
    from xbm import search
    from xbm.db import kv_get

    _seed_token(conn)
    upsert_bookmarks(conn, [{"id": "7", "text": "parylene both saved and liked", "author_username": "m"}], source="backfill")
    route = respx.get(LK).mock(side_effect=[
        httpx.Response(200, json=_page(["9", "8", "7", "6", "5"])),            # probe
        httpx.Response(200, json=_page(["9", "8", "7", "6", "5"], "c1")),      # page 1 (cap = 1 page)
    ])
    res = sync.sync(conn, settings, kind="like")
    assert res == {"new": 5, "pages": 1, "requests": 2} and route.call_count == 2
    assert kv_get(conn, "likes_backfill_token") == "c1"
    assert conn.execute("SELECT COUNT(*) FROM likes WHERE liked_at_est IS NULL").fetchone()[0] == 5  # initial: not "today"
    assert conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0] == 1  # likes never become bookmarks
    # search covers both, and can be narrowed
    both = search.search(conn, "t7", limit=5)
    assert both[0]["saved_as"] == ["bookmark", "like"]
    assert len(search.search(conn, "", search.Filters(source="like"), limit=50)) == 5
    assert len(search.search(conn, "", search.Filters(source="bookmark"), limit=50)) == 1
    # backfill resumes from the stored cursor and clears it at the end
    bf = respx.get(LK).mock(side_effect=[httpx.Response(200, json=_page(["4", "3"]))])
    out = sync.backfill_likes(conn, settings, pages=3)
    assert out["new"] == 2 and out["exhausted"] and "pagination_token=c1" in str(bf.calls.last.request.url)
    assert kv_get(conn, "likes_backfill_token") is None


@respx.mock
def test_likes_probe_respects_min_page_size(conn, settings):
    _seed_token(conn)
    settings.x_probe_size = 2
    route = respx.get(LK).respond(200, json={"meta": {"result_count": 0}})
    assert sync.sync(conn, settings, kind="like")["new"] == 0
    assert "max_results=5" in str(route.calls.last.request.url)
