"""Local CPU embeddings (fastembed/ONNX) stored in a sqlite-vec table.

No external API: search keeps working if any cloud service is down, and the
model files are pre-fetched at install time so runtime never depends on
Hugging Face being reachable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
from typing import ClassVar

from .config import Settings
from .db import kv_get, kv_set, tx

log = logging.getLogger("xbm.embed")


class Embedder:
    _lock = threading.Lock()
    _instances: ClassVar[dict[str, Embedder]] = {}

    def __init__(self, settings: Settings):
        from fastembed import TextEmbedding  # heavy import; keep lazy

        self.settings = settings
        self.model = TextEmbedding(
            model_name=settings.embed_model,
            cache_dir=str(settings.model_cache),
            threads=int(os.environ.get("XBM_EMBED_THREADS", "2")),
        )
        self.dim = len(next(iter(self.model.embed(["dimension probe"]))))

    @classmethod
    def get(cls, settings: Settings) -> Embedder:
        with cls._lock:
            inst = cls._instances.get(settings.embed_model)
            if inst is None:
                inst = cls._instances[settings.embed_model] = cls(settings)
            return inst

    def docs(self, texts: list[str]) -> list[list[float]]:
        # small batches bound ONNX activation memory (512-token docs x batch); the
        # 2-3 GB container also hosts the server's own copy of the model
        return [v.tolist() for v in self.model.embed(texts, batch_size=4)]

    def query(self, text: str) -> list[float]:
        return next(iter(self.model.embed([self.settings.embed_query_prefix + text]))).tolist()


def ensure_vec_table(conn: sqlite3.Connection, settings: Settings, dim: int) -> None:
    """(Re)create the vector table if the model or dimension changed."""
    cur = kv_get(conn, "embed_model")
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'vec'").fetchone()
    if exists and cur == {"model": settings.embed_model, "dim": dim}:
        return
    with tx(conn):
        conn.execute("DROP TABLE IF EXISTS vec")
        conn.execute("DELETE FROM embed_meta")
        conn.execute(f"CREATE VIRTUAL TABLE vec USING vec0(embedding float[{dim}] distance_metric=cosine)")
        kv_set(conn, "embed_model", {"model": settings.embed_model, "dim": dim})
    log.info("vector table (re)built for %s (dim %d)", settings.embed_model, dim)


def doc_text(r: sqlite3.Row) -> str:
    parts = [
        f"@{r['author_username']}" if r["author_username"] else "",
        r["author_name"] or "",
        r["text"] or "",
        f"Quoting @{r['quoted_author']}: {r['quoted_text']}" if r["quoted_text"] else "",
        r["summary"] or "",
        " ".join(json.loads(r["categories_json"] or "[]")),
        " ".join(json.loads(r["tags_json"] or "[]")),
        r["image_desc"] or "",
        r["link_title"] or "",
        r["link_summary"] or "",
    ]
    return "\n".join(p for p in parts if p)[:3000]


def run(conn: sqlite3.Connection, settings: Settings, *, embedder: Embedder | None = None, batch: int = 16) -> dict:
    emb = embedder or Embedder.get(settings)
    ensure_vec_table(conn, settings, emb.dim)
    rows = conn.execute(
        """SELECT t.pk, t.author_username, t.author_name, t.text, t.quoted_text, t.quoted_author,
                  e.summary, e.categories_json, e.tags_json, e.image_desc, e.link_title, e.link_summary,
                  m.text_hash
           FROM tweets t JOIN bookmarks b ON b.tweet_pk = t.pk
           LEFT JOIN enrichment e ON e.tweet_pk = t.pk
           LEFT JOIN embed_meta m ON m.tweet_pk = t.pk"""
    ).fetchall()
    todo = []
    for r in rows:
        text = doc_text(r)
        h = hashlib.sha256(text.encode()).hexdigest()[:24]
        if r["text_hash"] != h:
            todo.append((r["pk"], text, h))
    for i in range(0, len(todo), batch):
        chunk = todo[i : i + batch]
        vecs = emb.docs([t for _, t, _ in chunk])
        with tx(conn):
            for (pk, _, h), v in zip(chunk, vecs, strict=True):
                conn.execute("DELETE FROM vec WHERE rowid = ?", (pk,))
                conn.execute("INSERT INTO vec(rowid, embedding) VALUES(?, ?)", (pk, json.dumps(v)))
                conn.execute(
                    "INSERT INTO embed_meta(tweet_pk, model, text_hash) VALUES(?, ?, ?) "
                    "ON CONFLICT(tweet_pk) DO UPDATE SET model = excluded.model, text_hash = excluded.text_hash",
                    (pk, settings.embed_model, h),
                )
    if todo:
        log.info("embedded %d bookmark(s)", len(todo))
    return {"embedded": len(todo)}
