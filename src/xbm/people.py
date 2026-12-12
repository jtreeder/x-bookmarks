"""Find X accounts of people who work at companies the owner follows closely.

Uses GET /2/users/search (name, handle and bio match) per company, with the
`affiliation` expansion so verified-organization badges count as hard
evidence. Haiku then separates real employees (current or former) from fan,
news and parody accounts and scores each person for relevance. Accounts that
already appear among the owner's bookmark authors are flagged.

Budget-capped like the demo: users are billed per returned user, so each
company's page size is checked against the remaining budget before the call.
Results go to kv 'people_report'.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

import anthropic

from .config import Settings
from .db import kv_get, kv_set, tx, utcnow
from .demo import PRICE_USER, Budget, _get
from .xapi import XApiError, XClient

log = logging.getLogger("xbm.people")

# (label, search query). Queries are plain names: the endpoint matches name,
# handle and bio, which is where employees state their employer.
COMPANIES: list[tuple[str, str]] = [
    ("Neuralink", "Neuralink"),
    ("Paradromics", "Paradromics"),
    ("Synchron", "Synchron"),
    ("Precision Neuroscience", "Precision Neuroscience"),
    ("Blackrock Neurotech", "Blackrock Neurotech"),
    ("Merge Labs", "Merge Labs"),
    ("Forest Neurotech", "Forest Neurotech"),
    ("Motif Neurotech", "Motif Neurotech"),
    ("Axoft", "Axoft"),
    ("Echo Neurotechnologies", "Echo Neurotechnologies"),
    ("Physical Intelligence", "Physical Intelligence"),
    ("Astera", "Astera Institute"),
]

USER_FIELDS = "description,public_metrics,location,url,verified_type,created_at,affiliation,connection_status"

PEOPLE_TOOL = {
    "name": "record_people",
    "description": "Classify each account and score the real people.",
    "input_schema": {
        "type": "object",
        "properties": {
            "people": {"type": "array", "items": {"type": "object", "properties": {
                "username": {"type": "string"},
                "kind": {"type": "string", "enum": ["employee", "former_employee", "founder_exec", "company_account",
                                                    "fan_or_news", "unrelated"]},
                "company": {"type": "string"},
                "role": {"type": "string", "description": "role/team from the bio, '' if unknown"},
                "score": {"type": "integer", "minimum": 0, "maximum": 10,
                          "description": "worth following for him: technical depth, overlap with implants/microfab/"
                                         "reliability/hardware, posts substance, Bay Area"},
                "why": {"type": "string", "description": "one short clause"}},
                "required": ["username", "kind", "company", "role", "score", "why"]}},
            "summary": {"type": "string", "description": "2 sentences, honest: did this find people worth following"},
        },
        "required": ["people", "summary"],
    },
}


def _users(page: dict) -> tuple[list[dict], dict[str, dict]]:
    inc = {u["id"]: u for u in (page.get("includes") or {}).get("users", [])}
    return page.get("data") or [], inc


def _affiliation(u: dict, inc: dict[str, dict]) -> str:
    a = u.get("affiliation")
    if not isinstance(a, dict):
        return ""
    uid = a.get("user_id") or (a.get("user_ids") or [None])[0]
    org = inc.get(str(uid)) if uid else None
    return (org or {}).get("username") or a.get("description") or ""


def _classify(api: anthropic.Anthropic, settings: Settings, users: list[dict], source: str) -> dict:
    body = "\n".join(
        f"@{u['username']} | {u.get('name', '')} | company searched: {u['_company']} | "
        f"affiliation badge: {u.get('_aff') or 'none'} | followers {u.get('public_metrics', {}).get('followers_count', 0)} | "
        f"posts {u.get('public_metrics', {}).get('tweet_count', 0)} | loc {u.get('location', '')} | bio: "
        f"{(u.get('description') or '').replace(chr(10), ' ')[:300]}"
        for u in users
    )
    msg = api.messages.create(
        model=settings.enrich_model, max_tokens=8000,
        system=(f"{settings.owner_context} He lives in Oakland. These accounts came from {source}. Decide who actually works or worked there (bio or affiliation badge must say so; "
                "do not guess from interest alone) and score whether he should follow them. Fan, news, parody and "
                "investor-hype accounts are fan_or_news. Classify every account. Call record_people."),
        tools=[PEOPLE_TOOL], tool_choice={"type": "tool", "name": "record_people"},
        messages=[{"role": "user", "content": body}],
    )
    block = next((b for b in msg.content if getattr(b, "type", "") == "tool_use"), None)
    return dict(block.input) if block else {"people": [], "summary": "model returned nothing"}


def run(conn: sqlite3.Connection, settings: Settings, budget_usd: float = 2.0, per_company: int = 15) -> dict:
    xc = XClient(conn, settings)
    api = anthropic.Anthropic(api_key=settings.anthropic_api_key.get_secret_value(), max_retries=4, timeout=180)
    budget = Budget(budget_usd)
    seen: dict[str, dict] = {}
    errors: dict[str, str] = {}
    for label, q in COMPANIES:
        if not budget.can(per_company * PRICE_USER):
            errors[label] = "skipped: budget"
            continue
        try:
            page = _get(xc, "/users/search", {"query": q, "max_results": per_company,
                                             "user.fields": USER_FIELDS, "expansions": "affiliation"})
        except XApiError as e:
            errors[label] = str(e)[:200]
            log.warning("people search %s: %s", label, e)
            if "HTTP 403" in str(e) or "HTTP 401" in str(e):
                break  # endpoint not available on this plan; don't burn retries on the rest
            continue
        data, inc = _users(page)
        budget.add((len(data) + len(inc)) * PRICE_USER)
        for u in data:
            if u["id"] not in seen:
                u["_company"], u["_aff"] = label, _affiliation(u, inc)
                seen[u["id"]] = u
    users = list(seen.values())
    result: dict[str, Any] = {"people": [], "summary": "no accounts returned"}
    if users:
        result = _classify(api, settings, users, "an X people search (name/handle match) for companies he tracks")
    _decorate(conn, result, users)
    report = {"generated": utcnow(), "strategy": "user search", "x_cost_usd": round(budget.spent, 3), "accounts_seen": len(users),
              "errors": errors, **result}
    with tx(conn):
        kv_set(conn, "people_report", report)
    real = [p for p in result.get("people", []) if p.get("kind") in ("employee", "former_employee", "founder_exec")]
    return {"x_cost_usd": report["x_cost_usd"], "accounts_seen": len(users), "people": len(real), "errors": errors}


COMPANY_HANDLES = ["neuralink", "synchroninc", "paradromics", "PrecisionNeuro_", "BlackrockNeuro_", "merge",
                   "axoft_us", "motifneuro", "ArborNeuro", "physical_int", "AsteraInstitute"]


def run_following(conn: sqlite3.Connection, settings: Settings, budget_usd: float = 1.75,
                  max_following: int = 400) -> dict:
    """Second strategy: official company accounts mostly follow their own staff,
    so read each company's following list (cheapest lists first, skipping
    any longer than max_following) and classify those accounts."""
    xc = XClient(conn, settings)
    api = anthropic.Anthropic(api_key=settings.anthropic_api_key.get_secret_value(), max_retries=4, timeout=180)
    budget = Budget(budget_usd)
    page = _get(xc, "/users/by", {"usernames": ",".join(COMPANY_HANDLES), "user.fields": "public_metrics"})
    orgs = page.get("data") or []
    budget.add(len(orgs) * PRICE_USER)
    orgs.sort(key=lambda o: (o.get("public_metrics") or {}).get("following_count", 10**9))
    seen: dict[str, dict] = {}
    done, skipped = {}, {}
    org_ids = {o["id"] for o in orgs}
    for o in orgs:
        n = (o.get("public_metrics") or {}).get("following_count", 0)
        if n > max_following or not budget.can(n * PRICE_USER):
            skipped[o["username"]] = n
            continue
        token: str | None = None
        got = 0
        while True:
            params: dict[str, Any] = {"max_results": 1000, "user.fields": USER_FIELDS}
            if token:
                params["pagination_token"] = token
            try:
                pg = _get(xc, f"/users/{o['id']}/following", params)
            except XApiError as e:
                if "HTTP 403" in str(e) or "HTTP 401" in str(e):
                    raise XApiError("following lists need the follows.read scope: run `xbm x-login` once and "
                                    "approve, then retry") from e
                raise
            data = pg.get("data") or []
            budget.add(len(data) * PRICE_USER)
            for u in data:
                got += 1
                if u["id"] in org_ids:
                    continue
                if u["id"] in seen:
                    seen[u["id"]]["_company"] += f", {o['username']}"
                else:
                    u["_company"], u["_aff"] = o["username"], ""
                    seen[u["id"]] = u
            token = (pg.get("meta") or {}).get("next_token")
            if not token:
                break
        done[o["username"]] = got
    users = list(seen.values())
    result: dict[str, Any] = {"people": [], "summary": "no accounts returned"}
    for i in range(0, len(users), 150):  # keep each classification call well inside the output budget
        part = _classify(api, settings, users[i:i + 150],
                         "the following lists of official accounts of companies he tracks (source = which company follows them)")
        result["people"] += part.get("people", [])
        result["summary"] = part.get("summary", "")
    _decorate(conn, result, users)
    report = {"generated": utcnow(), "strategy": "company following lists", "x_cost_usd": round(budget.spent, 3),
              "accounts_seen": len(users), "companies_read": done, "companies_skipped": skipped, **result}
    with tx(conn):
        kv_set(conn, "people_report", report)
    real = [p for p in result["people"] if p.get("kind") in ("employee", "former_employee", "founder_exec")]
    return {"x_cost_usd": report["x_cost_usd"], "accounts_seen": len(users), "people": len(real),
            "read": done, "skipped": skipped}


def _decorate(conn: sqlite3.Connection, result: dict, users: list[dict]) -> None:
    known = {r[0].lower() for r in conn.execute(
        "SELECT DISTINCT t.author_username FROM tweets t JOIN bookmarks b ON b.tweet_pk = t.pk "
        "WHERE t.author_username IS NOT NULL")}
    by_name = {u["username"].lower(): u for u in users}
    for p in result.get("people", []):
        u = by_name.get(str(p.get("username", "")).lstrip("@").lower(), {})
        p["url"] = f"https://x.com/{u.get('username') or str(p.get('username', '')).lstrip('@')}"
        p["followers"] = (u.get("public_metrics") or {}).get("followers_count")
        p["posts"] = (u.get("public_metrics") or {}).get("tweet_count")
        p["bio"] = (u.get("description") or "")[:200]
        p["location"] = u.get("location", "")
        p["affiliation"] = u.get("_aff", "")
        p["followed_by"] = u.get("_company", "")
        p["in_bookmarks"] = (u.get("username") or "").lower() in known
        cs = u.get("connection_status") or []
        p["you_follow"], p["follows_you"] = "following" in cs, "followed_by" in cs
    # people you don't follow yet first; within that, by score
    result.get("people", []).sort(key=lambda p: (p.get("you_follow", False), -p.get("score", 0)))


def report(conn: sqlite3.Connection) -> dict:
    return kv_get(conn, "people_report", {"error": "no people search has been run"})


# ---- strategy 3: rank people by what they actually post ---------------------

VOICE_TOOL = {
    "name": "record_voices",
    "description": "Score each account on how much of what it posts is substantive ideas and hardware.",
    "input_schema": {
        "type": "object",
        "properties": {
            "voices": {"type": "array", "items": {"type": "object", "properties": {
                "username": {"type": "string"},
                "substance_ratio": {"type": "number", "description": "fraction of the sample that is original ideas, "
                                    "technical hardware/science content, build logs, or sharp takes (0-1)"},
                "score": {"type": "integer", "minimum": 0, "maximum": 10,
                          "description": "should he follow: ideas + hardware density, originality, overlap with his work"},
                "topics": {"type": "string", "description": "<= 8 words"},
                "best_post_id": {"type": "string"},
                "why": {"type": "string", "description": "one clause, concrete"}},
                "required": ["username", "substance_ratio", "score", "topics", "best_post_id", "why"]}},
        },
        "required": ["voices"],
    },
}


def _candidate_pool(conn: sqlite3.Connection, exclude: set[str]) -> list[tuple[str, str, float]]:
    """(author_id, username, weight) from local data only: bookmark authors (each
    bookmark = 1) and scout authors whose posts scored >= 6 (each = 0.5)."""
    w: dict[str, list] = {}
    for aid, name, n in conn.execute(
            "SELECT t.author_id, t.author_username, COUNT(*) FROM tweets t JOIN bookmarks b ON b.tweet_pk = t.pk "
            "WHERE t.author_id IS NOT NULL GROUP BY t.author_id"):
        w[aid] = [name or "", float(n)]
    for aid, name, n in conn.execute(
            "SELECT author_id, MAX(username), COUNT(*) FROM scout_posts WHERE score >= 6 AND author_id IS NOT NULL "
            "GROUP BY author_id"):
        w.setdefault(aid, [name or "", 0.0])[1] += 0.5 * n
    pool = [(aid, v[0], v[1]) for aid, v in w.items() if (v[0] or "").lower() not in exclude]
    return sorted(pool, key=lambda x: -x[2])


def run_content(conn: sqlite3.Connection, settings: Settings, budget_usd: float = 1.5,
                lookup: int = 50, timelines: int = 18, exclude: set[str] | None = None) -> dict:
    from .demo import PRICE_POST

    xc = XClient(conn, settings)
    api = anthropic.Anthropic(api_key=settings.anthropic_api_key.get_secret_value(), max_retries=4, timeout=180)
    budget = Budget(budget_usd)
    excl = {e.lower().lstrip("@") for e in (exclude or set())}
    pool = _candidate_pool(conn, excl)[:lookup]
    if not pool:
        return {"x_cost_usd": 0, "voices": 0, "note": "no candidates in local data"}
    # who do you already follow? connection_status rides along with a normal lookup
    page = _get(xc, "/users", {"ids": ",".join(a for a, _, _ in pool[:100]),
                               "user.fields": "description,public_metrics,location,connection_status"})
    users = {u["id"]: u for u in page.get("data") or []}
    budget.add(len(users) * PRICE_USER)
    fresh = [(aid, users[aid]) for aid, _, _ in pool
             if aid in users and "following" not in (users[aid].get("connection_status") or [])
             and not users[aid].get("protected")]
    samples: list[tuple[dict, list[dict]]] = []
    for aid, u in fresh[:timelines]:
        if not budget.can(10 * PRICE_POST):
            break
        try:
            tl = _get(xc, f"/users/{aid}/tweets", {"max_results": 10, "exclude": "retweets,replies",
                                                   "tweet.fields": "created_at,public_metrics"})
        except XApiError as e:
            log.warning("timeline %s: %s", u.get("username"), e)
            continue
        posts = tl.get("data") or []
        budget.add(len(posts) * PRICE_POST)
        if posts:
            samples.append((u, posts))
    voices: list[dict] = []
    if samples:
        body = "\n\n".join(
            f"=== @{u['username']} ({(u.get('public_metrics') or {}).get('followers_count', 0)} followers) bio: "
            f"{(u.get('description') or '').replace(chr(10), ' ')[:200]}\n"
            + "\n".join(f"[{p['id']}] {p.get('text', '')[:400].replace(chr(10), ' ')}" for p in posts)
            for u, posts in samples)
        msg = api.messages.create(
            model=settings.enrich_model, max_tokens=6000,
            system=(f"{settings.owner_context} He wants to follow people who post ideas and hardware on X: original "
                    "thinking, build logs, technical threads, sharp takes on hard tech. Politics, promos, memes, "
                    "news reposts and generic AI hype count against. Judge only from the posts shown. Call record_voices."),
            tools=[VOICE_TOOL], tool_choice={"type": "tool", "name": "record_voices"},
            messages=[{"role": "user", "content": body}],
        )
        block = next((b for b in msg.content if getattr(b, "type", "") == "tool_use"), None)
        voices = list((block.input if block else {}).get("voices", []))
    by_name = {u["username"].lower(): (u, posts) for u, posts in samples}
    weight = {name.lower(): wt for _, name, wt in pool}
    for v in voices:
        name = str(v.get("username", "")).lstrip("@")
        u, posts = by_name.get(name.lower(), ({}, []))
        v["username"] = u.get("username") or name
        v["url"] = f"https://x.com/{v['username']}"
        v["best_post_url"] = f"https://x.com/{v['username']}/status/{v.get('best_post_id')}"
        v["followers"] = (u.get("public_metrics") or {}).get("followers_count")
        v["bio"] = (u.get("description") or "")[:200]
        v["seen_in_your_data"] = weight.get(v["username"].lower(), 0)
    voices.sort(key=lambda v: (-v.get("score", 0), -v.get("substance_ratio", 0)))
    report = {"generated": utcnow(), "strategy": "content", "x_cost_usd": round(budget.spent, 3),
              "pool": len(pool), "already_following": len(users) - len(fresh), "sampled": len(samples),
              "voices": voices}
    with tx(conn):
        kv_set(conn, "voices_report", report)
    return {"x_cost_usd": report["x_cost_usd"], "pool": len(pool), "already_following": report["already_following"],
            "sampled": len(samples), "voices": len(voices)}
