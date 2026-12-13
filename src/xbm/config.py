"""Runtime configuration.

Everything comes from environment variables (systemd loads them from
/etc/xbm/xbm.env, mode 0640 root:xbm). Nothing secret is ever written to the
database except the X OAuth tokens, which must be rotated by the app itself.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_CATEGORIES = [
    "Neurotech & BCI",
    "Bioelectronics & implants",
    "Materials & microfabrication",
    "Semiconductors & hardware",
    "AI & ML",
    "Software & dev tools",
    "Science (other)",
    "Startups & business",
    "Careers & hiring",
    "Investing & finance",
    "Maker, DIY & home",
    "Health & fitness",
    "Food & coffee",
    "Culture & humor",
    "Other",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="XBM_", env_file=None, extra="ignore")

    data_dir: Path = Path("/var/lib/xbm")
    public_url: str = Field("http://localhost:8765", description="https://<host>.ts.net, no trailing slash")
    bind_host: str = "127.0.0.1"
    bind_port: int = 8765

    # X API (OAuth 2.0 user context, confidential client)
    x_client_id: str = ""
    x_client_secret: SecretStr = SecretStr("")
    x_probe_size: int = 5  # first page size when polling; keeps daily cost ~$0.005
    x_page_size: int = 100
    x_sync_likes: bool = True
    # first likes import reads this many pages of 100 (authors are billed per user,
    # so the deep history is pulled on demand with `xbm likes-backfill`)
    x_likes_initial_pages: int = 1
    x_likes_initial_size: int = 100  # page size for that first import (5..100)

    # Anthropic
    anthropic_api_key: SecretStr = SecretStr("")
    enrich_model: str = "claude-haiku-5-5"
    owner_context: str = "The owner is an engineer/scientist."  # one line that helps the model judge relevance
    enrich_concurrency: int = 4
    enrich_batch_limit: int = 400  # max items per scheduled run
    enrich_time_budget_s: int = 1500
    enrich_max_attempts: int = 5

    # Embeddings (local, CPU)
    embed_model: str = "BAAI/bge-base-en-v1.5"
    embed_query_prefix: str = "Represent this sentence for searching relevant passages: "

    # MCP connector auth: GitHub OAuth app, restricted to numeric user ids
    github_client_id: str = ""
    github_client_secret: SecretStr = SecretStr("")
    allowed_github_ids: str = ""  # comma-separated numeric ids (immutable, unlike logins)
    jwt_signing_key: SecretStr = SecretStr("")

    # Google Sheets mirror (optional)
    sheets_id: str = ""
    google_sa_file: Path | None = None

    # healthchecks.io-style ping URLs (optional). /fail and /start are appended.
    hc_cycle_url: str = ""
    hc_mirror_url: str = ""
    hc_backup_url: str = ""

    # Scout (daily X search for Bay Area events/people); hard daily cap bounds cost
    scout_daily_post_cap: int = 120  # 120 x $0.005 = $0.60/day worst case
    scout_per_query: int = 25
    scout_feed_key: SecretStr = SecretStr("")  # capability key for /scout/feed (read by the event radar)
    scout_interests: str = (
        "hardware, BCI / neurotech, neural implants, bioelectronics, physical AI and robotics, materials science and "
        "engineering, microfabrication / MEMS / semiconductors, AI-assisted hardware development; neuro community get-togethers"
    )
    hc_scout_url: str = ""

    backup_keep_days: int = 14
    categories_file: Path | None = None

    @field_validator("public_url")
    @classmethod
    def _strip_slash(cls, v: str) -> str:
        return v.rstrip("/")

    # ---- derived paths -------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / "xbm.sqlite3"

    @property
    def lock_dir(self) -> Path:
        return self.data_dir / "locks"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def model_cache(self) -> Path:
        return self.data_dir / "models"

    @property
    def x_redirect_uri(self) -> str:
        return f"{self.public_url}/x/callback"

    def allowed_ids(self) -> set[str]:
        return {s.strip() for s in self.allowed_github_ids.split(",") if s.strip()}

    def categories(self) -> list[str]:
        if self.categories_file and self.categories_file.exists():
            cats = [
                ln.strip()
                for ln in self.categories_file.read_text().splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")
            ]
            if cats:
                return cats
        return list(DEFAULT_CATEGORIES)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
