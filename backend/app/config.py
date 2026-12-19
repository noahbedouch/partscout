"""App settings, read from environment variables (and the repo-root .env file)."""

import json
from pathlib import Path
from typing import Annotated, Any

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")

    anthropic_api_key: str = ""
    # The only model app.pricing.PRICES has a price for. Others work for local
    # development, but the demo spend guard and live evals refuse a model without a
    # price, so add its price there before switching.
    anthropic_model: str = "claude-haiku-5-5"
    agent_max_iterations: int = 10

    catalog_path: Path = REPO_ROOT / "catalog" / "seed_parts.json"
    # When set, the app reads the catalog from Postgres instead of catalog_path (which
    # then only seeds the database: python -m app.catalog.load).
    database_url: str | None = None
    # Sites allowed to call the API from a browser. In the environment: a JSON list, a
    # comma-separated list, or one URL. Trailing slashes are dropped, since a browser's
    # Origin header never has one.
    cors_origins: Annotated[list[str], NoDecode] = ["http://localhost:5173"]

    # Public demo spend limits (app.demo). Unset means unlimited, as in local development.
    demo_daily_cap_usd: float | None = None
    demo_total_cap_usd: float | None = None
    demo_runs_per_hour: int | None = None  # per visitor
    demo_run_cap_usd: float = 0.03  # one design's ceiling, about 10x a typical run
    demo_max_concurrent: int = 2

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_origins(cls, value: Any) -> Any:
        if isinstance(value, str):
            text = value.strip()
            value = json.loads(text) if text.startswith("[") else text.split(",")
        if isinstance(value, list):
            return [str(v).strip().rstrip("/") for v in value if str(v).strip()]
        return value

    @property
    def demo_limited(self) -> bool:
        return any(
            v is not None
            for v in (self.demo_daily_cap_usd, self.demo_total_cap_usd, self.demo_runs_per_hour)
        )


settings = Settings()
