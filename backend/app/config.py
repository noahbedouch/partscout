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
    cors_origins: list[str] = ["http://localhost:5173"]


settings = Settings()
