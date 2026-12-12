from xbm.db import kv_get
import json
from types import SimpleNamespace

import httpx
import respx
from conftest import gql_tweet  # noqa: F401  (keeps fixture module import order stable)
from starlette.testclient import TestClient

from xbm import scout, server, xapi

SEARCH = "https://api.x.com/2/tweets/search/recent"


def _seed_token(conn):
    xapi._save_tokens(conn, {"access_token": "a0", "refresh_token": "r0", "expires_in": 7200}, user_id="U1", username="jt")


def _page(ids, newest=None):
    return {"data": [{"id": i, "text": f"Neurotech happy hour in Oakland {i} https://lu.ma/x{i}", "author_id": f"u{i}",
                      "created_at": "2026-12-12T10:00:00.000Z",
                      "entities": {"urls": [{"expanded_url": f"https://lu.ma/x{i}"}]}} for i in ids],
            "meta": {"newest_id": newest or (ids[0] if ids else None), "result_count": len(ids)}}


@respx.mock
def test_fetch_uses_since_id_and_respects_cap(conn, settings, monkeypatch):
    _seed_token(conn)
    monkeypatch.setattr(settings, "scout_daily_post_cap", 3)
    route = respx.get(SEARCH).mock(side_effect=[httpx.Response(200, json=_page(["3", "2"])),
                                                 httpx.Response(200, json=_page(["5"]))])
    q = {"a": "neurotech", "b": "hardware", "c": "materials"}
    res = scout.fetch(conn, settings, q)
    assert res["new_posts"] == 3 and res["skipped_for_cap"] == ["c"]  # cap hit before the third query
    assert "since_id" not in str(route.calls[0].request.url) and "max_results=10" in str(route.calls[0].request.url)
    assert conn.execute("SELECT since_id FROM scout_queries WHERE name='a'").fetchone()[0] == "3"
    # next day: since_id is sent, so already-paid posts are never re-read
    monkeypatch.setattr(scout, "_today", lambda: "2099-01-01")
    route2 = respx.get(SEARCH).mock(return_value=httpx.Response(200, json=_page([], newest=None)))
    scout.fetch(conn, settings, {"a": "neurotech"})
    assert "since_id=3" in str(route2.calls.last.request.url)


def _fake_api(verdicts):
    def create(**kw):
        ids = [chunk.split("]")[0].strip() for chunk in kw["messages"][0]["content"].split("[id ")[1:]]
        items = [dict(verdicts.get(i, {"kind": "noise", "score": 1, "reason": "meh"}), id=i) for i in ids]
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"items": items})])
    return SimpleNamespace(messages=SimpleNamespace(create=create))


def _insert(conn, pid, text="x"):
    conn.execute("INSERT INTO scout_posts(id, query, author_id, text, created_at, urls_json, first_seen) VALUES(?,?,?,?,?,?,?)",
                 (pid, "q", "a" + pid, text, "2026-12-12T00:00:00Z", "[]", "2099-01-01T00:00:00Z"))


def test_triage_and_feed(conn, settings, monkeypatch):
    for pid in ("1", "2", "3", "4"):
        _insert(conn, pid)
    api = _fake_api({
        "1": {"kind": "event", "score": 9, "reason": "neurotech mixer in Oakland",
              "event": {"title": "NeuroTech Oakland", "date": "2099-02-01", "city": "Oakland", "link": "https://lu.ma/n"}},
        "2": {"kind": "event", "score": 8, "reason": "past event", "event": {"date": "2000-01-01"}},
        "3": {"kind": "person", "score": 8, "reason": "BCI founder hosting dinners"},
        "4": {"kind": "event", "score": 9, "reason": "bad date", "event": {"date": "next Tuesday"}},
    })
    assert scout.triage(conn, settings, api=api) == {"triaged": 4}
    monkeypatch.setattr(scout, "_today", lambda: "2099-01-15")
    f = scout.feed(conn, settings, days=365000)
    titles = [e.get("event", {}).get("title") for e in f["events"]]
    assert "NeuroTech Oakland" in titles
    assert all(e.get("event", {}).get("date") != "2000-01-01" for e in f["events"])  # past events dropped
    assert any(e["why"] == "bad date" for e in f["events"])  # unparseable date kept, date nulled
    assert f["people_groups_opportunities"][0]["kind"] == "person"
    assert conn.execute("SELECT event_date FROM scout_posts WHERE id='4'").fetchone()[0] is None


def test_upgrade_suggestion(conn, settings):
    assert scout.upgrade_suggestion(conn) is None
    for a in range(9):
        for k in range(2):
            pid = f"{a}{k}"
            _insert(conn, pid)
            conn.execute("UPDATE scout_posts SET author_id=?, score=7, kind='event', triaged=1, first_seen=? WHERE id=?",
                         (f"auth{a}", "2099-01-01T00:00:00Z", pid))
    assert "9 accounts" in scout.upgrade_suggestion(conn)


def test_feed_route_requires_key(settings, monkeypatch):
    monkeypatch.setattr(server, "_load_embedder", lambda s: None)
    key = "k" * 40
    monkeypatch.setattr(settings, "scout_feed_key", type(settings.scout_feed_key)(key))
    http = TestClient(server.create_app().http_app(path="/mcp"))
    assert http.get("/scout/feed").status_code == 404
    assert http.get("/scout/feed", params={"key": "wrong"}).status_code == 404
    r = http.get("/scout/feed", params={"key": key})
    assert r.status_code == 200 and set(json.loads(r.text)) >= {"events", "people_groups_opportunities"}


@respx.mock
def test_demo_budget_and_resilience(conn, settings, monkeypatch):
    from xbm import demo

    _seed_token(conn)
    respx.get(url__regex=r".*/liked_tweets.*").respond(200, json={"data": [{"id": "9", "text": "a tool", "author_id": "u"}],
                                                                    "includes": {"users": [{"id": "u", "username": "x"}]}, "meta": {}})
    respx.get(url__regex=r".*/users/.*/tweets.*").respond(200, json={"data": []})
    respx.get(SEARCH).respond(403, json={"title": "Forbidden"})
    monkeypatch.setattr(demo, "_pick", lambda api, s, goal, posts: {"picks": [], "signal_ratio": 0.5, "verdict": "ok"})
    monkeypatch.setattr(demo.anthropic, "Anthropic", lambda **k: None)
    out = demo.run(conn, settings, budget_usd=0.5)
    assert out["cases"]["likes"][0] == "ok" and out["cases"]["competitors"][0] == "error"  # one failure doesn't sink the rest
    assert out["x_cost_total_usd"] <= 0.5
    rep = demo.report(conn)
    assert rep["cases"]["likes"]["fetched"] == 1
    # budget guard refuses a search that would exceed the cap
    b = demo.Budget(0.1)
    try:
        demo._search(None, b, "q", 50)
        raise AssertionError("should have refused")
    except demo.XApiError as e:
        assert "budget" in str(e)


@respx.mock
def test_people_search_classifies_and_flags(conn, settings, monkeypatch):
    from xbm import people

    _seed_token(conn)
    monkeypatch.setattr(people, "COMPANIES", [("Neuralink", "Neuralink"), ("Synchron", "Synchron")])
    respx.get(url__regex=r".*/users/search\?.*query=Neuralink.*").respond(200, json={
        "data": [{"id": "1", "username": "eng1", "name": "E", "description": "Thin films @neuralink",
                  "affiliation": {"user_ids": ["99"]}},
                 {"id": "2", "username": "fan", "name": "F", "description": "Neuralink news"}],
        "includes": {"users": [{"id": "99", "username": "neuralink"}]}})
    respx.get(url__regex=r".*/users/search\?.*query=Synchron.*").respond(403, json={"title": "Forbidden"})
    seen = {}

    def create(**kw):
        seen["body"] = kw["messages"][0]["content"]
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"summary": "s", "people": [
            {"username": "fan", "kind": "fan_or_news", "company": "Neuralink", "role": "", "score": 1, "why": "x"},
            {"username": "@eng1", "kind": "employee", "company": "Neuralink", "role": "thin films", "score": 9, "why": "y"}]})])

    monkeypatch.setattr(people.anthropic, "Anthropic", lambda **kw: SimpleNamespace(messages=SimpleNamespace(create=create)))
    res = people.run(conn, settings, budget_usd=1.0, per_company=10)
    assert res["people"] == 1 and res["accounts_seen"] == 2 and "HTTP 403" in res["errors"]["Synchron"]
    assert res["x_cost_usd"] == 0.03  # two users plus the org expansion
    assert "affiliation badge: neuralink" in seen["body"]
    rep = people.report(conn)
    assert rep["people"][0]["username"] == "@eng1" and rep["people"][0]["url"] == "https://x.com/eng1"
    assert people.run(conn, settings, budget_usd=0.05, per_company=10)["errors"]["Neuralink"] == "skipped: budget"


@respx.mock
def test_people_following_strategy_budget_and_skip(conn, settings, monkeypatch):
    from xbm import people

    _seed_token(conn)
    respx.get(url__regex=r".*/users/by\?.*").respond(200, json={"data": [
        {"id": "10", "username": "bigco", "public_metrics": {"following_count": 5000}},
        {"id": "11", "username": "smallco", "public_metrics": {"following_count": 3}}]})
    fol = respx.get(url__regex=r".*/users/11/following.*").mock(side_effect=[
        httpx.Response(200, json={"data": [{"id": "1", "username": "eng"}, {"id": "10", "username": "bigco"}],
                                  "meta": {"next_token": "t"}}),
        httpx.Response(200, json={"data": [{"id": "2", "username": "pm"}], "meta": {}})])

    def create(**kw):
        assert "following lists" in kw["system"]
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"summary": "s", "people": [
            {"username": "eng", "kind": "employee", "company": "smallco", "role": "", "score": 8, "why": "y"},
            {"username": "pm", "kind": "employee", "company": "smallco", "role": "", "score": 5, "why": "y"}]})])

    monkeypatch.setattr(people.anthropic, "Anthropic", lambda **kw: SimpleNamespace(messages=SimpleNamespace(create=create)))
    res = people.run_following(conn, settings, budget_usd=1.0, max_following=400)
    assert res["skipped"] == {"bigco": 5000} and res["read"] == {"smallco": 3} and res["people"] == 2
    assert "pagination_token=t" in str(fol.calls[1].request.url)
    assert res["x_cost_usd"] == 0.05  # 2 org lookups + 3 followed accounts
    assert people.report(conn)["people"][0]["followed_by"] == "smallco"


@respx.mock
def test_people_content_skips_followed_and_ranks(conn, settings, monkeypatch):
    from xbm import people

    _seed_token(conn)
    for i, (aid, name) in enumerate([("a1", "builder"), ("a2", "followed"), ("a3", "skipme")]):
        conn.execute("INSERT INTO tweets(id, author_id, author_username, text, source, updated_at) VALUES(?,?,?,?,?,?)",
                     (f"t{i}", aid, name, "x", "api", "2099"))
        conn.execute("INSERT INTO bookmarks(tweet_pk, first_seen_at) VALUES((SELECT pk FROM tweets WHERE id=?), '2099')", (f"t{i}",))
    respx.get(url__regex=r".*/2/users\?ids=.*").respond(200, json={"data": [
        {"id": "a1", "username": "builder"}, {"id": "a2", "username": "followed", "connection_status": ["following"]}]})
    tl = respx.get(url__regex=r".*/users/a1/tweets.*").respond(200, json={"data": [{"id": "p1", "text": "my PCB bring-up log"}]})
    respx.get(url__regex=r".*/users/a2/tweets.*").respond(500)

    def create(**kw):
        assert "@builder" in kw["messages"][0]["content"] and "@followed" not in kw["messages"][0]["content"]
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"voices": [
            {"username": "builder", "substance_ratio": 0.8, "score": 8, "topics": "pcb", "best_post_id": "p1", "why": "y"}]})])

    monkeypatch.setattr(people.anthropic, "Anthropic", lambda **kw: SimpleNamespace(messages=SimpleNamespace(create=create)))
    res = people.run_content(conn, settings, budget_usd=1.0, exclude={"@SkipMe"})
    assert res == {"x_cost_usd": 0.025, "pool": 2, "already_following": 1, "sampled": 1, "voices": 1}
    assert "exclude=retweets%2Creplies" in str(tl.calls[0].request.url)
    assert kv_get(conn, "voices_report", {})["voices"][0]["best_post_url"] == "https://x.com/builder/status/p1"
