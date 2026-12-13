"""Hybrid search: FTS5 (BM25) + vector KNN, fused with reciprocal-rank fusion,
then structured filters. Degrades to keyword-only if embeddings are missing."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("xbm.search")
RRF_K = 60
CANDIDATES = 200
_WORD = re.compile(r"[\w][\w\-\.']*", re.UNICODE)
_STOP = {"a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have", "i", "in", "is", "it", "its", "my", "of", "on", "or", "so", "that", "the", "this", "to", "was", "were", "what", "which", "with", "about", "thing", "saw", "someone", "something", "post", "tweet", "bookmark"}


@dataclass
class Filters:
    category: str | None = None
    author: str | None = None
    since: str | None = None  # ISO date or datetime
    until: str | None = None
    content_type: str | None = None
    has_media: bool | None = None
    tag: str | None = None
    source: str | None = None  # 'bookmark' | 'like'


def fts_query(q: str) -> str | None:
    terms = [t.lower() for t in _WORD.findall(q)]
    terms = [t for t in terms if t not in _STOP and len(t) > 1] or [t.lower() for t in _WORD.findall(q)]
    if not terms:
        return None
    out = []
    for t in dict.fromkeys(terms):
        t = t.replace('"', "")
        out.append(f'"{t}"*' if len(t) >= 4 else f'"{t}"')
    return " OR ".join(out)


def _filter_sql(f: Filters) -> tuple[str, list[Any]]:
    where, args = [], []
    if f.category:
        where.append("EXISTS (SELECT 1 FROM json_each(e.categories_json) WHERE lower(value) LIKE lower(?))")
        args.append(f"%{f.category}%")
    if f.tag:
        where.append(
            "(EXISTS (SELECT 1 FROM json_each(e.tags_json) WHERE lower(value) = lower(?)) "
            "OR EXISTS (SELECT 1 FROM user_tags u WHERE u.tweet_pk = t.pk AND lower(u.tag) = lower(?)))"
        )
        args += [f.tag, f.tag]
    if f.author:
        a = f.author.lstrip("@")
        where.append("(lower(t.author_username) = lower(?) OR lower(t.author_name) LIKE lower(?) OR lower(t.quoted_author) = lower(?))")
        args += [a, f"%{a}%", a]
    if f.since:
        where.append("COALESCE(b.saved_at, t.created_at) >= ?")
        args.append(f.since)
    if f.until:
        where.append("COALESCE(b.saved_at, t.created_at) <= ?")
        args.append(f.until if "T" in f.until else f.until + "T23:59:59Z")
    if f.content_type:
        where.append("e.content_type = ?")
        args.append(f.content_type)
    if f.source in ("bookmark", "like"):
        where.append("instr(b.kinds, ?) > 0")
        args.append(f.source)
    if f.has_media is not None:
        where.append("t.media_json != '[]'" if f.has_media else "t.media_json = '[]'")
    return (" AND ".join(where) or "1"), args


BASE = """
SELECT t.pk, t.id, t.author_username, t.author_name, t.text, t.created_at, t.quoted_text, t.quoted_author,
       t.urls_json, t.media_json, b.saved_at, b.kinds, e.status AS enrich_status, e.summary, e.categories_json,
       e.tags_json, e.content_type, e.image_desc, e.link_url, e.link_title, e.link_summary,
       (SELECT json_group_array(tag) FROM user_tags u WHERE u.tweet_pk = t.pk) AS user_tags
FROM tweets t JOIN saved b ON b.tweet_pk = t.pk LEFT JOIN enrichment e ON e.tweet_pk = t.pk
"""


def _fmt(r: sqlite3.Row, *, full: bool = False, score: float | None = None, why: list[str] | None = None) -> dict:
    urls = json.loads(r["urls_json"] or "[]")
    media = json.loads(r["media_json"] or "[]")
    text = r["text"] or ""
    d = {
        "id": r["id"],
        "url": f"https://x.com/{r['author_username'] or 'i'}/status/{r['id']}",
        "author": f"@{r['author_username']}" if r["author_username"] else None,
        "author_name": r["author_name"],
        "posted": r["created_at"],
        "saved": r["saved_at"],
        "saved_as": sorted(set((r["kinds"] or "").split(",")) - {""}),
        "text": text if full else (text[:400] + ("…" if len(text) > 400 else "")),
        "summary": r["summary"],
        "categories": json.loads(r["categories_json"] or "[]"),
        "tags": sorted(set(json.loads(r["tags_json"] or "[]")) | set(json.loads(r["user_tags"] or "[]"))),
        "content_type": r["content_type"],
        "link": r["link_url"] or (urls[0]["expanded_url"] if urls else None),
        "link_title": r["link_title"],
        "has_images": bool(media),
    }
    if full:
        d.update(
            quoted={"author": r["quoted_author"], "text": r["quoted_text"]} if r["quoted_text"] else None,
            image_description=r["image_desc"],
            link_summary=r["link_summary"],
            all_links=[u.get("expanded_url") for u in urls],
            media=[m.get("url") for m in media],
            enrichment_status=r["enrich_status"],
        )
    if score is not None:
        d["score"] = round(score, 4)
        d["matched_by"] = why
    return {k: v for k, v in d.items() if v not in (None, [], "")}


def search(conn: sqlite3.Connection, query: str, filters: Filters | None = None, *, limit: int = 10, embedder=None) -> list[dict]:
    f = filters or Filters()
    fsql, fargs = _filter_sql(f)
    limit = max(1, min(50, limit))
    query = (query or "").strip()
    if not query:
        rows = conn.execute(
            BASE + f" WHERE {fsql} ORDER BY COALESCE(b.saved_at, t.created_at) DESC LIMIT ?", (*fargs, limit)
        ).fetchall()
        return [_fmt(r) for r in rows]

    ranks: dict[int, float] = {}
    why: dict[int, list[str]] = {}
    joins = "JOIN tweets t ON t.pk = c.rowid JOIN saved b ON b.tweet_pk = t.pk LEFT JOIN enrichment e ON e.tweet_pk = t.pk"
    fq = fts_query(query)
    if fq:
        try:
            # filters applied inside the candidate query so a narrow filter
            # (one author, one week) can't be starved by the candidate cap
            for i, (pk,) in enumerate(conn.execute(
                f"SELECT fts.rowid FROM fts {joins.replace('c.rowid', 'fts.rowid')} WHERE fts MATCH ? AND {fsql} "
                "ORDER BY bm25(fts, 1.0, 0.6, 0.8) LIMIT ?", (fq, *fargs, CANDIDATES)
            )):
                ranks[pk] = ranks.get(pk, 0) + 1 / (RRF_K + i + 1)
                why.setdefault(pk, []).append("keyword")
        except sqlite3.OperationalError as e:
            log.warning("fts query failed (%s): %s", fq, e)
    if embedder is not None and conn.execute("SELECT 1 FROM sqlite_master WHERE name='vec'").fetchone():
        try:
            qv = json.dumps(embedder.query(query))
            if fsql == "1":  # unfiltered: ANN index
                cur = conn.execute("SELECT rowid, distance FROM vec WHERE embedding MATCH ? AND k = ?", (qv, CANDIDATES))
            else:  # filtered: exact distance over the filtered set (small; a few ms)
                cur = conn.execute(
                    f"SELECT c.rowid, vec_distance_cosine(c.embedding, ?) AS d FROM vec c {joins} "
                    f"WHERE {fsql} ORDER BY d LIMIT ?", (qv, *fargs, CANDIDATES)
                )
            for i, (pk, _dist) in enumerate(cur):
                ranks[pk] = ranks.get(pk, 0) + 1 / (RRF_K + i + 1)
                why.setdefault(pk, []).append("semantic")
        except Exception as e:  # noqa: BLE001 - keyword results still useful
            log.warning("vector search failed: %s", e)
    if not ranks:
        return []
    pks = list(ranks)
    rows = conn.execute(BASE + f" WHERE t.pk IN ({','.join('?' * len(pks))})", pks).fetchall()
    rows.sort(key=lambda r: ranks[r["pk"]], reverse=True)
    return [_fmt(r, score=ranks[r["pk"]], why=why[r["pk"]]) for r in rows[:limit]]


def get(conn: sqlite3.Connection, tweet_id: str) -> dict | None:
    s = (tweet_id or "").strip()
    m = re.search(r"/status(?:es)?/(\d+)", s) or re.fullmatch(r"(\d+)", s)
    if not m:
        return None
    r = conn.execute(BASE + " WHERE t.id = ?", (m.group(1),)).fetchone()
    return _fmt(r, full=True) if r else None


def categories(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT j.value AS category, COUNT(*) AS n FROM enrichment e, json_each(e.categories_json) j
           GROUP BY j.value ORDER BY n DESC"""
    ).fetchall()
    return [{"category": r["category"], "count": r["n"]} for r in rows]
