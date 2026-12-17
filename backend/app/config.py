"""App settings, read from environment variables (and the repo-root .env file)."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")

    anthropic_api_key: str = ""
    # Cheap model while developing; switch to claude-sonnet-5-5 for demos and evals.
    anthropic_model: str = "claude-haiku-5-5"
    agent_max_iterations: int = 10

    catalog_path: Path = REPO_ROOT / "catalog" / "seed_parts.json"
    # A JSON list in the environment, e.g. CORS_ORIGINS='["https://x.netlify.app"]'.
    cors_origins: list[str] = ["http://localhost:5173"]

    # Public demo spend limits (app.demo). Unset means unlimited, as in local development.
    demo_daily_cap_usd: float | None = None
    demo_total_cap_usd: float | None = None
    demo_runs_per_hour: int | None = None  # per visitor
    demo_run_cap_usd: float = 0.03  # one design's ceiling, about 10x a typical run
    demo_max_concurrent: int = 2

    @property
    def demo_limited(self) -> bool:
        return any(
            v is not None
            for v in (self.demo_daily_cap_usd, self.demo_total_cap_usd, self.demo_runs_per_hour)
        )


settings = Settings()
