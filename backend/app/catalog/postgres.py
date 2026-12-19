"""The catalog in Postgres: what the catalog needs once it outgrows a JSON file.

Each part is one row. The columns search filters on are real columns with indexes;
the full record is a JSONB document, so adding a spec field needs no migration. The
interfaces a part provides or requires live in their own table, so "parts that provide
dc_motor" is an indexed lookup instead of a scan of every document.

Keyword search keeps the memory catalog's exact rule (every word appears as a substring
of the search text) and runs it as LIKE '%word%' over a pg_trgm trigram GIN index. The
agent picks parts from these results, so both backends must return the same ones;
tests/test_catalog_postgres.py checks that.

The schema is created by the Alembic migrations in backend/migrations.
"""

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from sqlalchemy import (
    Column,
    Engine,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Select,
    Table,
    Text,
    create_engine,
    exists,
    func,
    make_url,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.catalog.base import logic_matches, query_words
from app.config import REPO_ROOT
from app.models import Category, InterfaceType, LogicLevel, Part

ALEMBIC_INI = REPO_ROOT / "backend" / "alembic.ini"

metadata = MetaData()

parts = Table(
    "parts",
    metadata,
    Column("id", Text, primary_key=True),
    # Order in the source catalog. Breaks price ties the way the memory catalog does.
    Column("position", Integer, nullable=False),
    Column("name", Text, nullable=False),
    Column("manufacturer", Text, nullable=False),
    Column("category", Text, nullable=False),
    Column("price_usd", Float, nullable=False),
    Column("logic_level", Text, nullable=False),
    # base.search_text(part): lowercased once at load, so queries match it directly.
    Column("search_text", Text, nullable=False),
    Column("data", JSONB, nullable=False),  # the whole Part, as JSON
    Index("ix_parts_price", "price_usd", "position"),
    Index("ix_parts_category_price", "category", "price_usd", "position"),
    Index(
        "ix_parts_search_trgm",
        "search_text",
        postgresql_using="gin",
        postgresql_ops={"search_text": "gin_trgm_ops"},
    ),
)

part_interfaces = Table(
    "part_interfaces",
    metadata,
    Column("part_id", Text, ForeignKey("parts.id", ondelete="CASCADE"), primary_key=True),
    Column("direction", Text, primary_key=True),  # "provided" or "required"
    Column("type", Text, primary_key=True),  # an InterfaceType value
    Column("count", Integer, nullable=False),
    Index("ix_part_interfaces_lookup", "direction", "type", "part_id"),
)


def engine_for(url: str) -> Engine:
    """Accepts the plain postgresql:// URLs hosts hand out and uses the psycopg 3 driver."""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix) :]
    return create_engine(url, pool_pre_ping=True)


def migrate(url: str) -> None:
    """Bring the database at `url` up to the latest schema (alembic upgrade head)."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))  # configparser escaping
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")


def reset_schema(url: str, *, name_suffix: str) -> None:
    """Drop everything in the database at `url` and migrate it from scratch, for tests
    and the benchmark. Refuses (RuntimeError) unless the database name ends in
    `name_suffix`, so a mistyped URL can't wipe a real catalog."""

    def refuse_unless_suffixed(name: str) -> None:
        if not name.endswith(name_suffix):
            raise RuntimeError(
                f"refusing to wipe database {name!r}: its name must end in {name_suffix}"
            )

    refuse_unless_suffixed(make_url(url).database or "")
    engine = engine_for(url)
    try:
        with engine.begin() as conn:
            # Checked again on the live connection: URL query options (?dbname=...) can
            # point the driver at a different database than the path names.
            refuse_unless_suffixed(conn.execute(text("SELECT current_database()")).scalar_one())
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    finally:
        engine.dispose()
    migrate(url)


def _like_pattern(word: str) -> str:
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class PostgresCatalog:
    # The verifier looks up the same parts many times per design. Catalog rows change
    # only when the loader runs, so a short-lived cache saves the round trips without
    # serving stale specs for long. It's bounded (least recently used goes first), since
    # /parts/{id} lets anyone look up arbitrary ids, misses included.
    CACHE_SECONDS = 60.0
    CACHE_SIZE = 1024

    def __init__(self, engine: Engine, clock: Callable[[], float] = time.monotonic) -> None:
        self.engine = engine
        self._clock = clock
        self._cache: OrderedDict[str, tuple[float, Part | None]] = OrderedDict()
        self._lock = threading.Lock()

    @classmethod
    def connect(cls, url: str) -> "PostgresCatalog":
        return cls(engine_for(url))

    def __len__(self) -> int:
        with self.engine.connect() as conn:
            return int(conn.execute(select(func.count()).select_from(parts)).scalar_one())

    def get(self, part_id: str) -> Part | None:
        # FastAPI runs sync endpoints on a thread pool, so requests share this cache
        # concurrently. The lock guards the OrderedDict; the query runs outside it.
        with self._lock:
            now = self._clock()
            hit = self._cache.get(part_id)
            if hit is not None and now - hit[0] < self.CACHE_SECONDS:
                self._cache.move_to_end(part_id)
                return hit[1]
        with self.engine.connect() as conn:
            data = conn.execute(select(parts.c.data).where(parts.c.id == part_id)).scalar()
        part = Part.model_validate(data) if data is not None else None
        with self._lock:
            self._cache[part_id] = (now, part)
            self._cache.move_to_end(part_id)
            while len(self._cache) > self.CACHE_SIZE:
                self._cache.popitem(last=False)
        return part

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def search(
        self,
        *,
        category: Category | None = None,
        query: str | None = None,
        max_price_usd: float | None = None,
        logic_level: LogicLevel | None = None,
        provides: InterfaceType | None = None,
        limit: int = 20,
    ) -> list[Part]:
        stmt = self.search_statement(
            category=category,
            query=query,
            max_price_usd=max_price_usd,
            logic_level=logic_level,
            provides=provides,
            limit=limit,
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).scalars().all()
        return [Part.model_validate(data) for data in rows]

    @staticmethod
    def search_statement(
        *,
        category: Category | None = None,
        query: str | None = None,
        max_price_usd: float | None = None,
        logic_level: LogicLevel | None = None,
        provides: InterfaceType | None = None,
        limit: int = 20,
    ) -> Select[tuple[Any]]:
        """The SELECT search() runs; separate so app.catalog.bench can EXPLAIN it."""
        stmt = select(parts.c.data)
        if category is not None:
            stmt = stmt.where(parts.c.category == category.value)
        if max_price_usd is not None:
            stmt = stmt.where(parts.c.price_usd <= max_price_usd)
        if logic_level is not None:
            levels = [lv.value for lv in logic_matches(logic_level)]
            stmt = stmt.where(parts.c.logic_level.in_(levels))
        if provides is not None:
            stmt = stmt.where(
                exists().where(
                    part_interfaces.c.part_id == parts.c.id,
                    part_interfaces.c.direction == "provided",
                    part_interfaces.c.type == provides.value,
                )
            )
        for word in query_words(query):
            stmt = stmt.where(parts.c.search_text.like(_like_pattern(word), escape="\\"))
        return stmt.order_by(parts.c.price_usd, parts.c.position).limit(limit)
