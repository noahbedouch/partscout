"""Parts catalog. The agent's tools reach parts only through it.

Two backends behind one interface (base.Catalog):
  - MemoryCatalog: catalog/seed_parts.json in memory. Unit tests and offline evals use
    it, and so does the app when DATABASE_URL isn't set.
  - PostgresCatalog: the catalog in Postgres, for a catalog too big to hold in memory.
    The app uses it whenever DATABASE_URL is set.
They return the same results for the same query (tests/test_catalog_postgres.py).
"""

from app.catalog.base import Catalog
from app.catalog.memory import MemoryCatalog
from app.config import settings

__all__ = ["Catalog", "MemoryCatalog", "open_catalog"]


def open_catalog() -> Catalog:
    if not settings.database_url:
        return MemoryCatalog.from_json(settings.catalog_path)
    from app.catalog.postgres import PostgresCatalog

    catalog = PostgresCatalog.connect(settings.database_url)
    if len(catalog) == 0:
        raise RuntimeError(
            "the Postgres catalog is empty; run `uv run alembic upgrade head` and "
            "`uv run python -m app.catalog.load` from backend/"
        )
    return catalog
