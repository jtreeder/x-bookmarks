"""SQLite storage: schema, migrations, connection setup.

Design notes
- WAL mode + busy_timeout so the MCP server (reader) and timer jobs (writers)
  never block each other; writers are additionally serialized by a file lock.
- tweets.pk is an explicit INTEGER PRIMARY KEY so rowids stay stable across
  VACUUM; FTS5 and sqlite-vec rows are keyed by it.
- Migrations are forward-only, idempotent, and tracked in PRAGMA user_version.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import sqlite_vec

MIGRATIONS: list[str] = [
    # 1: core schema
    """
    CREATE TABLE tweets (
        pk              INTEGER PRIMARY KEY,
        id              TEXT NOT NULL UNIQUE,
        author_id       TEXT,
        author_username TEXT,
        author_name     TEXT,
        text            TEXT NOT NULL DEFAULT '',
        created_at      TEXT,
        lang            TEXT,
        conversation_id TEXT,
        quoted_id       TEXT,
        quoted_text     TEXT,
        quoted_author   TEXT,
        urls_json       TEXT NOT NULL DEFAULT '[]',
        media_json      TEXT NOT NULL DEFAULT '[]',
        raw_json        TEXT,
        source          TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    );
    CREATE TABLE bookmarks (
        tweet_pk          INTEGER PRIMARY KEY REFERENCES tweets(pk) ON DELETE CASCADE,
        first_seen_at     TEXT NOT NULL,
        bookmarked_at_est TEXT,
        sort_index        TEXT
    );
    CREATE INDEX bookmarks_time ON bookmarks(bookmarked_at_est);
    CREATE TABLE enrichment (
        tweet_pk        INTEGER PRIMARY KEY REFERENCES tweets(pk) ON DELETE CASCADE,
        status          TEXT NOT NULL DEFAULT 'pending',  -- pending|done|failed
        attempts        INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT,
        last_error      TEXT,
        version         INTEGER NOT NULL DEFAULT 0,
        summary         TEXT,
        categories_json TEXT NOT NULL DEFAULT '[]',
        tags_json       TEXT NOT NULL DEFAULT '[]',
        content_type    TEXT,
        image_desc      TEXT,
        link_url        TEXT,
        link_title      TEXT,
        link_summary    TEXT,
        model           TEXT,
        updated_at      TEXT
    );
    CREATE INDEX enrichment_queue ON enrichment(status, next_attempt_at);
    CREATE TABLE user_tags (
        tweet_pk INTEGER NOT NULL REFERENCES tweets(pk) ON DELETE CASCADE,
        tag      TEXT NOT NULL,
        PRIMARY KEY (tweet_pk, tag)
    );
    CREATE TABLE embed_meta (
        tweet_pk  INTEGER PRIMARY KEY REFERENCES tweets(pk) ON DELETE CASCADE,
        model     TEXT NOT NULL,
        text_hash TEXT NOT NULL
    );
    CREATE VIRTUAL TABLE fts USING fts5(
        body, author, extra,
        tokenize = 'porter unicode61 remove_diacritics 2'
    );
    CREATE TABLE kv (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE oauth_tokens (
        provider      TEXT PRIMARY KEY,
        access_token  TEXT NOT NULL,
        refresh_token TEXT,
        expires_at    INTEGER NOT NULL,
        scope         TEXT,
        user_id       TEXT,
        username      TEXT,
        updated_at    TEXT NOT NULL
    );
    CREATE TABLE oauth_state (
        state      TEXT PRIMARY KEY,
        verifier   TEXT NOT NULL,
        created_at INTEGER NOT NULL
    );
    CREATE TABLE import_tokens (
        token_hash TEXT PRIMARY KEY,
        expires_at INTEGER NOT NULL
    );
    CREATE TABLE job_runs (
        id          INTEGER PRIMARY KEY,
        job         TEXT NOT NULL,
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        ok          INTEGER,
        detail      TEXT
    );
    CREATE INDEX job_runs_job ON job_runs(job, id);
    """,
    # 2: short links for the X authorization URL (easy to open from a phone)
    """
    ALTER TABLE oauth_state ADD COLUMN short_code TEXT;
    ALTER TABLE oauth_state ADD COLUMN url TEXT;
    CREATE UNIQUE INDEX oauth_state_short ON oauth_state(short_code);
    """,
    # 3: repair v1.0 initial API imports that stamped every bookmark with the import time
    #    (rows first seen within 10 min of the very first sync, only if that batch was big)
    """
    UPDATE bookmarks SET bookmarked_at_est = NULL
    WHERE sort_index IS NULL
      AND bookmarked_at_est = first_seen_at
      AND first_seen_at <= strftime('%Y-%m-%dT%H:%M:%SZ', (SELECT MIN(first_seen_at) FROM bookmarks), '+10 minutes')
      AND (SELECT COUNT(*) FROM bookmarks b2 WHERE b2.first_seen_at <=
           strftime('%Y-%m-%dT%H:%M:%SZ', (SELECT MIN(first_seen_at) FROM bookmarks), '+10 minutes')) > 20;
    """,
    # 4: scout - daily X search for Bay Area events / groups / people
    """
    CREATE TABLE scout_queries (
        name      TEXT PRIMARY KEY,
        since_id  TEXT,
        last_run  TEXT
    );
    CREATE TABLE scout_posts (
        id          TEXT PRIMARY KEY,
        query       TEXT NOT NULL,
        author_id   TEXT,
        username    TEXT,
        text        TEXT NOT NULL,
        created_at  TEXT,
        urls_json   TEXT NOT NULL DEFAULT '[]',
        first_seen  TEXT NOT NULL,
        triaged     INTEGER NOT NULL DEFAULT 0,
        kind        TEXT,
        score       INTEGER,
        reason      TEXT,
        event_json  TEXT,
        event_date  TEXT,
        reported_at TEXT
    );
    CREATE INDEX scout_posts_pending ON scout_posts(triaged);
    CREATE INDEX scout_posts_feed ON scout_posts(kind, score, event_date);
    CREATE TABLE scout_usage (
        day       TEXT PRIMARY KEY,
        posts     INTEGER NOT NULL DEFAULT 0,
        users     INTEGER NOT NULL DEFAULT 0
    );
    """,
    # 5: likes, plus one "saved" view (bookmarks + likes) that search/embed read from
    """
    CREATE TABLE likes (
        tweet_pk      INTEGER PRIMARY KEY REFERENCES tweets(pk) ON DELETE CASCADE,
        first_seen_at TEXT NOT NULL,
        liked_at_est  TEXT
    );
    CREATE INDEX likes_time ON likes(liked_at_est);
    CREATE VIEW saved AS
      SELECT tweet_pk, MAX(saved_at) AS saved_at, group_concat(kind, ',') AS kinds FROM (
        SELECT tweet_pk, bookmarked_at_est AS saved_at, 'bookmark' AS kind FROM bookmarks
        UNION ALL
        SELECT tweet_pk, liked_at_est, 'like' FROM likes
      ) GROUP BY tweet_pk;
    """,
]


def utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30, check_same_thread=False)
    else:
        conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    if not readonly:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for i, sql in enumerate(MIGRATIONS[current:], start=current + 1):
        # executescript() would commit implicitly, so run each statement inside
        # one explicit transaction: a failed migration leaves no partial schema.
        with tx(conn):
            for stmt in _split_sql(sql):
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {i}")
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _split_sql(sql: str) -> list[str]:
    stmts, buf = [], []
    for line in sql.splitlines():
        buf.append(line)
        candidate = "\n".join(buf).strip()
        if candidate.endswith(";") and sqlite3.complete_statement(candidate):
            stmts.append(candidate)
            buf = []
    tail = "\n".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit IMMEDIATE transaction (takes the write lock up front)."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def open_db(path: Path) -> sqlite3.Connection:
    conn = connect(path)
    conn.isolation_level = None  # we manage transactions explicitly
    migrate(conn)
    return conn


# ---- kv helpers ---------------------------------------------------------

def kv_get(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def kv_set(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value)),
    )
