from __future__ import annotations

import hashlib
import math
import re
from typing import ClassVar

import pytest

from xbm import config
from xbm.db import open_db


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("XBM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XBM_PUBLIC_URL", "http://localhost:8765")
    monkeypatch.setenv("XBM_X_CLIENT_ID", "cid")
    monkeypatch.setenv("XBM_X_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("XBM_ANTHROPIC_API_KEY", "sk-test")
    config.get_settings.cache_clear()
    s = config.get_settings()
    s.data_dir.mkdir(parents=True, exist_ok=True)
    yield s
    config.get_settings.cache_clear()


@pytest.fixture
def conn(settings):
    c = open_db(settings.db_path)
    yield c
    c.close()


class FakeEmbedder:
    """Deterministic bag-of-words hashing embedder: lets tests exercise the
    vector path (incl. 'semantic' synonyms via a tiny alias map)."""

    dim = 64
    ALIASES: ClassVar[dict[str, str]] = {"bci": "neural", "brain": "neural", "implant": "neural", "electrode": "neural", "battery": "energy", "cells": "energy"}

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for w in re.findall(r"[a-z]+", text.lower()):
            w = self.ALIASES.get(w, w)
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % self.dim] += 1
        n = math.sqrt(sum(x * x for x in v)) or 1
        return [x / n for x in v]

    def docs(self, texts):
        return [self._vec(t) for t in texts]

    def query(self, text):
        return self._vec(text)


@pytest.fixture
def fake_embedder():
    return FakeEmbedder()


# ---- payload fixtures ------------------------------------------------------

def gql_tweet(tid, text, *, screen_name="alice", name="Alice", new_core=True, quoted=None, media=None, urls=None,
              note=None, wrap=False, created="Tue Mar 04 18:00:00 +0000 2025"):
    user = {"__typename": "User", "rest_id": "u-" + screen_name}
    if new_core:
        user["core"] = {"screen_name": screen_name, "name": name}
        user["legacy"] = {}
    else:
        user["legacy"] = {"screen_name": screen_name, "name": name}
    legacy = {
        "full_text": text,
        "created_at": created,
        "lang": "en",
        "conversation_id_str": tid,
        "entities": {"urls": urls or []},
    }
    if media:
        legacy["extended_entities"] = {"media": media}
        legacy["entities"]["media"] = media
    t = {"__typename": "Tweet", "rest_id": tid, "core": {"user_results": {"result": user}}, "legacy": legacy}
    if quoted:
        t["quoted_status_result"] = {"result": quoted}
        legacy["quoted_status_id_str"] = quoted["rest_id"]
    if note:
        t["note_tweet"] = {"note_tweet_results": {"result": {"text": note, "entity_set": {"urls": urls or []}}}}
    if wrap:
        return {"__typename": "TweetWithVisibilityResults", "tweet": t}
    return t


def gql_page(entries):
    return {
        "data": {
            "bookmark_timeline_v2": {
                "timeline": {
                    "instructions": [
                        {
                            "type": "TimelineAddEntries",
                            "entries": [
                                *[
                                    {
                                        "entryId": f"tweet-{sid}",
                                        "sortIndex": sort,
                                        "content": {"entryType": "TimelineTimelineItem",
                                                    "itemContent": {"itemType": "TimelineTweet", "tweet_results": {"result": res}}},
                                    }
                                    for sid, sort, res in entries
                                ],
                                {"entryId": "cursor-bottom-123", "content": {"value": "abc"}},
                            ],
                        }
                    ]
                }
            }
        }
    }


# a sortIndex that decodes to 2025-06-01T00:00:00Z
def sort_index_for(iso_ms: int) -> str:
    return str((iso_ms - 1288834974657) << 22)
