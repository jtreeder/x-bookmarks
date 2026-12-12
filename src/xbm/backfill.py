"""One-time full-history import.

The official API only returns the newest ~800 bookmarks, so the complete
history is captured once from the logged-in web app (tools/capture-bookmarks.js
saves the raw GraphQL responses to a file) and parsed here.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from typing import Any

from .normalize import from_generic_rows, from_gql_payloads
from .store import upsert_bookmarks

MAX_IMPORT_BYTES = 300 * 1024 * 1024


def parse(data: bytes) -> tuple[list[dict], str]:
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError("file too large")
    text = data.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return [], "empty"
    if text[0] in "[{":
        obj: Any = json.loads(text)
        payloads = obj.get("responses") if isinstance(obj, dict) and "responses" in obj else obj
        payloads = payloads if isinstance(payloads, list) else [payloads]
        tweets = from_gql_payloads(payloads)
        if tweets:
            return tweets, "graphql"
        rows = [p for p in payloads if isinstance(p, dict)]
        return from_generic_rows(rows), "generic-json"
    return from_generic_rows(csv.DictReader(io.StringIO(text))), "csv"


def import_bytes(conn: sqlite3.Connection, data: bytes) -> dict:
    tweets, fmt = parse(data)
    if not tweets:
        return {"format": fmt, "parsed": 0, "new": 0, "updated": 0}
    # assign a stable order fallback for items without a decodable sortIndex
    res = upsert_bookmarks(conn, tweets, source="backfill")
    return {"format": fmt, "parsed": len(tweets), **res}
