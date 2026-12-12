# xbm — your X bookmarks, searchable by Claude

Self-hosted index of every X (Twitter) bookmark you've ever saved, enriched with
summaries, categories, image descriptions and linked-page summaries, and exposed
to Claude (web, desktop, mobile, Claude Code) as an MCP connector.

```
 X API (hourly, newest ~800)  ─┐
 browser capture (one-time,    ├─> SQLite (WAL) ─> enrich (Claude Haiku: summary, categories,
 full history)                ─┘     │               tags, image + link reading)
                                     ├─> embed (local bge-base, CPU) ─> sqlite-vec
                                     └─> FTS5
 Claude ──HTTPS──> Tailscale Funnel ──> xbm-server (FastMCP, GitHub OAuth, allowlisted user)
                                        hybrid search = BM25 + vectors, RRF-fused, filtered
```

Runs in one unprivileged Debian 13 LXC on Proxmox.

## Install

On the Proxmox host shell:

```bash
curl -fsSL https://raw.githubusercontent.com/jtreeder/x-bookmarks/main/deploy/install-host.sh | bash
```

That creates the container, installs everything, and walks you through
`xbm-configure` (Tailscale login, GitHub OAuth app, X app, Anthropic key, alerts,
X sign-in). Re-runnable at any time.

Then:

1. **Full history**: open `https://x.com/i/bookmarks`, paste `tools/capture-bookmarks.js` into
   the DevTools console, wait for the download, upload it at `https://<host>/import`
   (token from `xbm import-token`).
2. **Claude**: Settings → Connectors → *Add custom connector* → URL `https://<host>/mcp`,
   sign in with GitHub.

## What it costs

| Item | One-time | Ongoing |
|---|---|---|
| X API (pay-per-use; Owned Reads $0.001/post, deduped per day) | buy $5 credits | probe ≤ $0.005/day; new bookmarks ≈ $0.001–0.016 each incl. author/quote expansions → **~$0.30–2/mo** |
| Anthropic (Haiku 5.5, ≈$0.0005/bookmark) | backfill: ~$2.50 per 5,000 bookmarks | **pennies/mo** |
| Tailscale, GitHub, healthchecks.io, embeddings | free | free |

Set a monthly spending limit in the X developer console.

## Operations

| Task | Command (inside the CT: `pct enter <id>`) |
|---|---|
| Health | `xbm status` / `xbm doctor` / ask Claude "is my bookmark index healthy?" |
| Run now | `xbm cycle` |
| Logs | `journalctl -u xbm-server -u xbm-cycle -f`, `journalctl -t xbm-healthwatch` |
| Re-connect X | `xbm x-login` |
| Retry failed enrichments | `xbm enrich --retry-failed` |
| Upgrade (auto-rollback) | `xbm-update` |
| Restore a backup | `systemctl stop xbm-server xbm-cycle.timer; gunzip -c /var/lib/xbm/backups/<file> > /var/lib/xbm/xbm.sqlite3; rm -f /var/lib/xbm/xbm.sqlite3-{wal,shm}; chown xbm: /var/lib/xbm/xbm.sqlite3; systemctl start xbm-server xbm-cycle.timer` |
| Change categories | put one per line in a file, set `XBM_CATEGORIES_FILE`, then `UPDATE enrichment SET status='pending'` to re-classify |

## Failure modes and what handles them

| Failure | Detection | Handling |
|---|---|---|
| X refresh token rotation race | — | refresh only under flock; re-read after lock; commit before use (tested with 3 concurrent processes) |
| X token revoked / expired | cycle fails → healthchecks alert; `bookmarks_status` tool | `xbm x-login` |
| X credits exhausted | HTTP 402 → loud job failure | top up; spending limit prevents surprises |
| X rate limit | 429 | sleeps until `x-rate-limit-reset` |
| Anthropic key/credit/model problem | fatal → run aborts, nothing marked failed | fix key; items retried next run |
| One bad link/image/model output | per-item | exponential backoff, 5 attempts, still keyword-searchable |
| Malicious link → LAN (SSRF) | — | every hop resolved, non-global IPs refused, connect to the validated IP |
| Server crash / hang | systemd `Restart=always`; healthwatch every 5 min | restart |
| Funnel/tailscaled wedged | healthwatch public probe | restart tailscaled, re-apply funnel |
| Tailscale node key expiry (180 days default) | `xbm-configure` refuses to proceed silently | disable key expiry for the node |
| Box off / network down | healthchecks.io dead-man's switch (external) | email/push |
| Bad upgrade | `xbm-update` health gate | automatic rollback of code and DB |
| Disk/DB corruption | backup runs `integrity_check` | 14 days of gzipped snapshots + weekly vzdump of the CT |
| Embedding model unavailable | server logs | search degrades to keyword-only, never fails |
| GitHub API outage | token validation cached 10 min | connector unavailable until GitHub recovers |

## Security model

- Only `/mcp` exposes data, and it requires GitHub OAuth **and** your numeric GitHub user id
  (immutable, unlike usernames). The server refuses to start publicly without auth.
- `/import` requires a short-lived token (hashed at rest, 20 failed attempts/hour lockout).
- `/x/callback` is useless without a PKCE state issued in the last 15 minutes (single use).
- Secrets live in `/etc/xbm/xbm.env` (0640 root:xbm); the X tokens in the DB (0750 dir).
- Services run as an unprivileged user with systemd sandboxing inside an unprivileged LXC.

## Development

```bash
pip install -e '.[dev]' && pytest     # 39 tests: parsing, sync/billing logic, token rotation,
                                      # SSRF guard, enrichment failure policy, hybrid search,
                                      # backups, OAuth discovery, import auth
```
`deploy/requirements.lock` is hash-pinned (`uv pip compile --generate-hashes`); the tests
pass against exactly that set.
