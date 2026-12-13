import json

from conftest import gql_page, gql_tweet, sort_index_for

from xbm import backfill
from xbm.normalize import from_api_page, from_gql_payloads, snowflake_time
from xbm.store import upsert_bookmarks

JUN1 = 1748736000000  # 2025-06-01T00:00:00Z


def test_snowflake_decode():
    assert snowflake_time(sort_index_for(JUN1)) == "2025-06-01T00:00:00Z"
    assert snowflake_time("12") is None  # implausible
    assert snowflake_time("abc") is None


def test_gql_parse_variants():
    quoted = gql_tweet("200", "the original claim https://t.co/q1", screen_name="bob",
                       urls=[{"url": "https://t.co/q1", "expanded_url": "https://example.org/paper"}])
    media = [{"url": "https://t.co/m1", "type": "photo", "media_url_https": "https://pbs.twimg.com/media/A.jpg", "ext_alt_text": "a chart"}]
    p = gql_page([
        ("101", sort_index_for(JUN1), gql_tweet("101", "look at this https://t.co/m1", media=media)),
        ("102", sort_index_for(JUN1 - 86400000), gql_tweet("102", "short", note="the long note text https://t.co/x",
                                                            urls=[{"url": "https://t.co/x", "expanded_url": "https://github.com/a/b"}],
                                                            new_core=False, screen_name="carol", wrap=True)),
        ("103", "1", gql_tweet("103", "quoting https://t.co/qq", quoted=quoted,
                                urls=[{"url": "https://t.co/qq", "expanded_url": "https://x.com/bob/status/200"}])),
        ("104", "2", {"__typename": "TweetTombstone"}),
    ])
    out = from_gql_payloads([p, p])  # duplicates collapse
    assert [t["id"] for t in out] == ["101", "102", "103"]
    a, b, c = out
    assert a["text"] == "look at this" and a["media"][0]["alt_text"] == "a chart"
    assert a["bookmarked_at_est"] == "2025-06-01T00:00:00Z" and a["author_username"] == "alice"
    assert a["created_at"] == "2025-03-04T18:00:00Z"
    assert b["text"] == "the long note text https://github.com/a/b" and b["author_username"] == "carol"
    assert b["urls"][0]["expanded_url"] == "https://github.com/a/b"
    assert c["quoted_id"] == "200" and c["quoted_author"] == "bob"
    assert c["quoted_text"] == "the original claim https://example.org/paper"
    assert c["urls"] == []  # quote link is not an external link
    assert c["bookmarked_at_est"] is None  # sortIndex "1" is implausible


def test_api_page_parse():
    page = {
        "data": [{
            "id": "900", "text": "new thing https://t.co/a https://t.co/p", "author_id": "u1", "created_at": "2026-12-01T10:00:00.000Z",
            "entities": {"urls": [{"url": "https://t.co/a", "expanded_url": "https://arxiv.org/abs/2501.01234"},
                                  {"url": "https://t.co/p", "expanded_url": "https://x.com/u/status/900/photo/1", "media_key": "3_1"}]},
            "attachments": {"media_keys": ["3_1"]},
            "referenced_tweets": [{"type": "quoted", "id": "901"}],
        }],
        "includes": {
            "users": [{"id": "u1", "username": "dana", "name": "Dana"}, {"id": "u2", "username": "eve", "name": "Eve"}],
            "media": [{"media_key": "3_1", "type": "photo", "url": "https://pbs.twimg.com/media/B.jpg", "alt_text": "SEM image"}],
            "tweets": [{"id": "901", "text": "quoted body", "author_id": "u2"}],
        },
    }
    (t,) = from_api_page(page)
    assert t["text"] == "new thing https://arxiv.org/abs/2501.01234"
    assert t["created_at"] == "2026-12-01T10:00:00Z"
    assert [u["expanded_url"] for u in t["urls"]] == ["https://arxiv.org/abs/2501.01234"]
    assert t["media"][0]["url"].endswith("B.jpg") and t["quoted_author"] == "eve" and t["quoted_text"] == "quoted body"


def test_upsert_idempotent_and_never_blanks(conn):
    p = gql_page([("101", sort_index_for(JUN1), gql_tweet("101", "rich text"))])
    data = json.dumps({"responses": [p]}).encode()
    r1 = backfill.import_bytes(conn, data)
    r2 = backfill.import_bytes(conn, data)
    assert (r1["new"], r2["new"], r2["updated"]) == (1, 0, 1)
    # sparse generic import must not erase the richer record
    upsert_bookmarks(conn, [{"id": "101", "text": "", "urls": [], "media": []}], source="backfill")
    row = conn.execute("SELECT t.text, b.bookmarked_at_est FROM tweets t JOIN bookmarks b ON b.tweet_pk=t.pk").fetchone()
    assert row["text"] == "rich text" and row["bookmarked_at_est"] == "2025-06-01T00:00:00Z"
    assert conn.execute("SELECT COUNT(*) FROM enrichment WHERE status='pending'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM fts WHERE fts MATCH 'rich'").fetchone()[0] == 1


def test_generic_csv_import(conn):
    csv = b"url,text,username\nhttps://x.com/frank/status/555,hello csv,@frank\nnot-a-url,skip,\n"
    r = backfill.import_bytes(conn, csv)
    assert r == {"format": "csv", "parsed": 1, "new": 1, "updated": 0, "added": 1}
    assert conn.execute("SELECT author_username FROM tweets").fetchone()[0] == "frank"
