"""Alembic environment. The database URL comes from, in order: a URL set on the Alembic
config by code (app.catalog.postgres.migrate, used by tests and the benchmark), then
DATABASE_URL from settings."""

from logging.config import fileConfig

from alembic import context

from app.catalog.postgres import engine_for, metadata
from app.config import settings

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

url = config.get_main_option("sqlalchemy.url") or settings.database_url
if not url:
    raise SystemExit("DATABASE_URL isn't set; see .env.example")

with engine_for(url).connect() as connection:
    context.configure(connection=connection, target_metadata=metadata)
    with context.begin_transaction():
        context.run_migrations()
