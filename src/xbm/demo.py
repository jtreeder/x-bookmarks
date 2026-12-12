"""One-off, budget-capped demo of five candidate uses of X API access, so the
owner can judge which are worth paying for. Results are stored in kv
'demo_report' and served by the demo_report MCP tool.

Spend guard: every read is counted against XBM_DEMO_BUDGET_USD (default $5)
using X's published per-resource prices; a use case that would cross the
budget is skipped, never half-billed blindly.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any

import anthropic

from .config import Settings
from .db import kv_set, tx, utcnow
from .xapi import API, XApiError, XClient, access_token

log = logging.getLogger("xbm.demo")

PRICE_POST, PRICE_OWNED, PRICE_USER = 0.005, 0.001, 0.010


class Budget:
    def __init__(self, usd: float):
        self.limit, self.spent = usd, 0.0

    def can(self, usd: float) -> bool:
        return self.spent + usd <= self.limit

    def add(self, usd: float) -> None:
        self.spent = round(self.spent + usd, 4)


def _get(xc: XClient, path: str, params: dict) -> dict:
    for attempt in range(4):
        token, _ = access_token(xc.conn, xc.settings, client=xc.http)
        r = xc.http.get(f"{API}{path}", params=params, headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 200:
            return r.json()
        if r.status_code == 429:
            time.sleep(min(120, max(1, int(r.headers.get("x-rate-limit-reset", time.time() + 30)) - int(time.time()) + 1)))
            continue
        if r.status_code >= 500:
            time.sleep(2**attempt)
            continue
        raise XApiError(f"{path} HTTP {r.status_code}: {r.text[:300]}")
    raise XApiError(f"{path} failed after retries")


def _posts(page: dict) -> list[dict]:
    users = {u["id"]: u for u in (page.get("includes") or {}).get("users", [])}
    out = []
    for t in page.get("data") or []:
        u = users.get(t.get("author_id") or "", {})
        urls = [x.get("unwound_url") or x.get("expanded_url") for x in (t.get("entities") or {}).get("urls", [])]
        out.append({"id": t["id"], "author": u.get("username"), "author_id": t.get("author_id"),
                    "created_at": t.get("created_at"), "text": t.get("text", ""), "links": [x for x in urls if x],
                    "likes": (t.get("public_metrics") or {}).get("like_count")})
    return out


def _search(xc: XClient, budget: Budget, query: str, n: int, *, with_authors: bool = False) -> list[dict]:
    est = n * PRICE_POST + (n * PRICE_USER if with_authors else 0)
    if not budget.can(est):
        raise XApiError(f"skipped: would exceed demo budget (est ${est:.2f})")
    params: dict[str, Any] = {"query": query, "max_results": max(10, min(100, n)),
                              "tweet.fields": "created_at,author_id,entities,public_metrics"}
    if with_authors:
        params.update({"expansions": "author_id", "user.fields": "username,name"})
    page = _get(xc, "/tweets/search/recent", params)
    posts = _posts(page)
    budget.add(len(posts) * PRICE_POST + len((page.get("includes") or {}).get("users", [])) * PRICE_USER)
    return posts


# ---- Claude pass: pick the useful items and explain why -------------------

PICK_TOOL = {
    "name": "record_picks",
    "description": "Record the most useful items and an honest overall verdict.",
    "input_schema": {
        "type": "object",
        "properties": {
            "picks": {"type": "array", "maxItems": 8, "items": {"type": "object", "properties": {
                "id": {"type": "string"}, "headline": {"type": "string", "description": "<= 14 words, concrete"},
                "why": {"type": "string", "description": "one clause: why it matters to him"},
                "score": {"type": "integer", "minimum": 0, "maximum": 10}},
                "required": ["id", "headline", "why", "score"]}},
            "signal_ratio": {"type": "number", "description": "fraction of input items that are genuinely useful (0-1)"},
            "verdict": {"type": "string", "description": "2 sentences: is this use worth paying for him, honestly"},
        },
        "required": ["picks", "signal_ratio", "verdict"],
    },
}


def _pick(api: anthropic.Anthropic, settings: Settings, goal: str, posts: list[dict]) -> dict:
    if not posts:
        return {"picks": [], "signal_ratio": 0, "verdict": "No posts returned."}
    body = "\n\n".join(
        f"[id {p['id']}] @{p.get('author') or '?'} {p.get('created_at', '')[:10]}: {p['text'][:600]}"
        + (f"\nlinks: {', '.join(p['links'][:3])}" if p.get("links") else "")
        for p in posts[:120]
    )
    msg = api.messages.create(
        model=settings.enrich_model, max_tokens=2500,
        system=(f"{settings.owner_context} He lives in Oakland. You are evaluating one candidate use of X data for him. "
                f"Goal of this use: {goal}. Be strict and honest; do not inflate. Call record_picks."),
        tools=[PICK_TOOL], tool_choice={"type": "tool", "name": "record_picks"},
        messages=[{"role": "user", "content": body}],
    )
    block = next((b for b in msg.content if getattr(b, "type", "") == "tool_use"), None)
    out = dict(block.input) if block else {"picks": [], "signal_ratio": 0, "verdict": "model returned nothing"}
    by_id = {p["id"]: p for p in posts}
    for pk in out.get("picks", []):
        p = by_id.get(str(pk.get("id")), {})
        pk["url"] = f"https://x.com/{p.get('author') or 'i'}/status/{pk.get('id')}"
        pk["author"] = p.get("author")
        pk["text"] = p.get("text", "")[:280]
        pk["links"] = p.get("links", [])[:2]
    return out


# ---- the five use cases ---------------------------------------------------

def demo_likes(xc, budget, conn, settings, api) -> dict:
    _, uid = access_token(conn, settings, client=xc.http)
    posts, token, pages = [], None, 0
    while pages < 3 and budget.can(100 * PRICE_OWNED):
        params: dict[str, Any] = {"max_results": 100, "tweet.fields": "created_at,author_id,entities,public_metrics",
                                  "expansions": "author_id", "user.fields": "username"}
        if token:
            params["pagination_token"] = token
        page = _get(xc, f"/users/{uid}/liked_tweets", params)
        got = _posts(page)
        posts += got
        # owned read for posts; author objects may bill at the user rate, so count them conservatively
        budget.add(len(got) * PRICE_OWNED + len((page.get("includes") or {}).get("users", [])) * PRICE_USER)
        token = (page.get("meta") or {}).get("next_token")
        pages += 1
        if not token:
            break
    bookmarked = {r[0] for r in conn.execute("SELECT id FROM tweets")}
    overlap = sum(1 for p in posts if p["id"] in bookmarked)
    res = _pick(api, settings, "find liked posts he'd plausibly want to find again later (references, tools, papers, people) "
                "that he did NOT bookmark", [p for p in posts if p["id"] not in bookmarked])
    res.update(fetched=len(posts), already_bookmarked=overlap)
    return res


def demo_follow_accounts(xc, budget, conn, settings, api) -> dict:
    rows = conn.execute(
        """SELECT t.author_id, t.author_username, COUNT(*) n FROM tweets t JOIN enrichment e ON e.tweet_pk = t.pk
           WHERE t.author_id IS NOT NULL AND EXISTS (SELECT 1 FROM json_each(e.categories_json) c WHERE c.value IN
             ('Neurotech & BCI','Bioelectronics & implants','Materials & microfabrication','Semiconductors & hardware'))
           GROUP BY t.author_id ORDER BY n DESC LIMIT 15"""
    ).fetchall()
    posts = []
    for r in rows:
        if not budget.can(10 * PRICE_POST):
            break
        page = _get(xc, f"/users/{r['author_id']}/tweets",
                    {"max_results": 10, "exclude": "retweets,replies", "tweet.fields": "created_at,author_id,entities,public_metrics"})
        got = _posts(page)
        for p in got:
            p["author"] = r["author_username"]
        posts += got
        budget.add(len(got) * PRICE_POST)
    res = _pick(api, settings, "from the recent posts of the people he bookmarks most in his field, surface events, "
                "opportunities, technical results and intros worth acting on", posts)
    res.update(fetched=len(posts), accounts=[f"@{r['author_username']}" for r in rows])
    return res


def demo_competitors(xc, budget, conn, settings, api) -> dict:
    q = ('(Neuralink OR Paradromics OR Synchron OR "Precision Neuroscience" OR "Merge Labs" OR "Blackrock Neurotech" '
         'OR "Science Corp" OR "Axoft" OR "Motif Neurotech" OR "Forest Neurotech") -is:retweet -is:reply lang:en')
    posts = _search(xc, budget, q, 60, with_authors=True)
    res = _pick(api, settings, "competitive intelligence on BCI companies: hires, trials, regulatory news, technical "
                "claims, fundraises; ignore memes and hype", posts)
    res.update(fetched=len(posts))
    return res


def demo_lab_equipment(xc, budget, conn, settings, api) -> dict:
    q = ('("lab equipment" OR SEM OR "electron microscope" OR sputter OR "probe station" OR glovebox OR "cleanroom" '
         'OR "mask aligner" OR potentiostat OR "wire bonder") (auction OR liquidation OR "for sale" OR selling OR '
         '"shutting down" OR "free to a good home") -is:retweet lang:en')
    posts = _search(xc, budget, q, 50, with_authors=True)
    res = _pick(api, settings, "sourcing leads for buying used lab/test/fab equipment cheaply to use or resell on eBay "
                "(Bay Area pickup ideal)", posts)
    res.update(fetched=len(posts))
    return res


def demo_demand_signals(xc, budget, conn, settings, api) -> dict:
    q = ('("I wish there was" OR "someone should build" OR "is there a tool" OR "why is there no" OR "would pay for") '
         '(lab OR hardware OR fab OR PCB OR microscope OR cleanroom OR "test equipment" OR instrument OR sensor) '
         '-is:retweet lang:en')
    posts = _search(xc, budget, q, 50, with_authors=True)
    res = _pick(api, settings, "unmet needs from scientists/hardware engineers that could seed a hard-tech product or "
                "research idea for his Prospector idea loop", posts)
    res.update(fetched=len(posts))
    return res


CASES = [
    ("likes", "Index your likes", "est. ~$0.30 for 300", demo_likes),
    ("follow", "Follow high-signal accounts (X List proxy)", "est. ~$0.75 for 15 accounts", demo_follow_accounts),
    ("competitors", "BCI competitor feed", "est. ~$0.90", demo_competitors),
    ("lab_equipment", "Lab-equipment liquidation leads", "est. ~$0.75", demo_lab_equipment),
    ("demand", "Prospector demand signals", "est. ~$0.75", demo_demand_signals),
]


def run(conn: sqlite3.Connection, settings: Settings, budget_usd: float = 5.0) -> dict:
    xc = XClient(conn, settings)
    api = anthropic.Anthropic(api_key=settings.anthropic_api_key.get_secret_value(), max_retries=4, timeout=120)
    budget = Budget(budget_usd)
    report: dict[str, Any] = {"generated": utcnow(), "budget_usd": budget_usd, "cases": {}}
    for key, title, est, fn in CASES:
        before = budget.spent
        try:
            res = fn(xc, budget, conn, settings, api)
            res["status"] = "ok"
        except Exception as e:  # noqa: BLE001 - one failing case must not sink the demo
            log.warning("demo %s failed: %s", key, e)
            res = {"status": "error", "error": str(e)[:300]}
        res.update(title=title, estimate=est, x_cost_usd=round(budget.spent - before, 3))
        report["cases"][key] = res
        log.info("demo %s: %s, $%.3f", key, res["status"], res["x_cost_usd"])
    report["x_cost_total_usd"] = round(budget.spent, 3)
    with tx(conn):
        kv_set(conn, "demo_report", report)
    return {"x_cost_total_usd": report["x_cost_total_usd"],
            "cases": {k: (v["status"], v.get("fetched"), len(v.get("picks", []))) for k, v in report["cases"].items()}}


def report(conn: sqlite3.Connection) -> dict:
    from .db import kv_get

    return kv_get(conn, "demo_report", {"error": "no demo has been run"})


__all__ = ["json", "report", "run"]
