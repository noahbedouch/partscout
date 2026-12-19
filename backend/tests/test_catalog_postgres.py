"""The Postgres catalog against the memory catalog, on a real database.

Skipped unless TEST_DATABASE_URL is set. These tests wipe that database, so they refuse
to run unless its name ends in _test (CI starts one; locally, see the README). Never
point it at the DATABASE_URL the app uses. The agent chooses parts from search results,
so the two backends must agree exactly: same parts, same order.

Each test starts from a freshly migrated database (empty_db, or loaded_db with the seed
parts in it), so any one of them can run alone or in any order.
"""

import itertools
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from sqlalchemy import Engine, event, make_url, text

from app.catalog import MemoryCatalog, open_catalog
from app.catalog.load import load_parts
from app.catalog.postgres import PostgresCatalog, engine_for, reset_schema
from app.config import settings
from app.models import Category, InterfaceType, LogicLevel, Part

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL isn't set")


def reset() -> None:
    assert URL is not None
    reset_schema(URL, name_suffix="_test")


@pytest.fixture
def engine() -> Iterator[Engine]:
    assert URL is not None
    engine = engine_for(URL)
    yield engine
    engine.dispose()


@pytest.fixture
def empty_db(engine: Engine) -> Engine:
    """The test database, migrated, with no parts."""
    reset()
    return engine


@pytest.fixture
def loaded_db(empty_db: Engine, catalog: MemoryCatalog) -> Engine:
    """The test database, migrated, holding the seed catalog."""
    load_parts(empty_db, catalog.all())
    return empty_db


@pytest.fixture
def pg(loaded_db: Engine) -> PostgresCatalog:
    return PostgresCatalog(loaded_db)


def ids(parts: list[Part]) -> list[str]:
    return [p.id for p in parts]


def test_every_part_round_trips(pg: PostgresCatalog, catalog: MemoryCatalog) -> None:
    assert len(pg) == len(catalog)
    for part in catalog.all():
        assert pg.get(part.id) == part
    assert pg.get("does-not-exist") is None


def search_cases(catalog: MemoryCatalog) -> Iterator[dict[str, Any]]:
    words = sorted({w for p in catalog.all() for w in p.name.lower().split()})
    queries = [
        *words,
        "time of flight",
        "metal gear",
        "3.3v",
        "servo driver",
        "SERVO",  # case doesn't matter
        "  servo   micro ",  # nor extra spaces
        "%",  # LIKE wildcards are matched literally
        "_",
        "50%",
        "no-such-word",
    ]
    for q in queries:
        yield {"query": q, "limit": 25}
    for cat in Category:
        yield {"category": cat, "limit": 25}
        for level in (LogicLevel.V3_3, LogicLevel.V5):
            yield {"category": cat, "logic_level": level, "limit": 25}
    for kind in InterfaceType:
        yield {"provides": kind, "limit": 25}
    for price, limit in itertools.product([1, 3, 3.5, 5, 10, 50], [1, 3, 25]):
        yield {"max_price_usd": price, "limit": limit}
    yield {"category": Category.SENSOR, "query": "distance", "max_price_usd": 15, "limit": 10}
    yield {"provides": InterfaceType.PWM, "logic_level": LogicLevel.V3_3, "limit": 25}


def test_searches_match_the_memory_catalog(pg: PostgresCatalog, catalog: MemoryCatalog) -> None:
    cases = list(search_cases(catalog))
    assert len(cases) > 100
    for case in cases:
        assert ids(pg.search(**case)) == ids(catalog.search(**case)), case


def test_price_ties_keep_catalog_order(pg: PostgresCatalog, catalog: MemoryCatalog) -> None:
    prices = [p.price_usd for p in catalog.all()]
    assert len(prices) != len(set(prices))  # the seed catalog has ties to test
    assert ids(pg.search(limit=100)) == ids(catalog.search(limit=100))


def test_get_is_cached_briefly(loaded_db: Engine, catalog: MemoryCatalog) -> None:
    now = [0.0]
    pg = PostgresCatalog(loaded_db, clock=lambda: now[0])
    part = catalog.all()[0]
    assert pg.get(part.id) == part
    with loaded_db.begin() as conn:
        conn.execute(
            text("UPDATE parts SET data = jsonb_set(data, '{name}', '\"Renamed\"') WHERE id = :id"),
            {"id": part.id},
        )
    cached = pg.get(part.id)
    assert cached is not None and cached.name == part.name
    now[0] += PostgresCatalog.CACHE_SECONDS
    fresh = pg.get(part.id)
    assert fresh is not None and fresh.name == "Renamed"


def test_reload_updates_and_prune_removes(empty_db: Engine, catalog: MemoryCatalog) -> None:
    pg = PostgresCatalog(empty_db)
    seed = catalog.all()
    load_parts(empty_db, seed)
    load_parts(empty_db, seed)  # rerunning changes nothing
    assert len(pg) == len(seed)

    cheaper = seed[0].model_copy(update={"price_usd": 0.01})
    extra = seed[1].model_copy(update={"id": "temporary-part"})
    assert load_parts(empty_db, [cheaper, *seed[1:], extra]) == 0
    pg.clear_cache()
    got = pg.get(seed[0].id)
    assert got is not None and got.price_usd == 0.01
    assert ids(pg.search(limit=1)) == [seed[0].id]
    assert pg.get("temporary-part") is not None

    assert load_parts(empty_db, seed, prune=True) == 1
    pg.clear_cache()
    assert pg.get("temporary-part") is None
    assert len(pg) == len(seed)
    with empty_db.connect() as conn:
        orphans = conn.execute(
            text("SELECT count(*) FROM part_interfaces WHERE part_id = 'temporary-part'")
        ).scalar_one()
    assert orphans == 0  # its interfaces went with it


def test_open_catalog_picks_the_backend(
    loaded_db: Engine, monkeypatch: pytest.MonkeyPatch, catalog: MemoryCatalog
) -> None:
    monkeypatch.setattr(settings, "database_url", None)
    assert isinstance(open_catalog(), MemoryCatalog)

    monkeypatch.setattr(settings, "database_url", URL)
    opened = open_catalog()
    assert isinstance(opened, PostgresCatalog)
    assert len(opened) == len(catalog)
    opened.engine.dispose()

    reset()
    with pytest.raises(RuntimeError, match="empty"):
        open_catalog()


def test_reset_refuses_a_database_not_named_for_tests() -> None:
    with pytest.raises(RuntimeError, match="refusing to wipe"):
        reset_schema("postgresql://user:pw@localhost:5432/partscout", name_suffix="_test")


def test_reset_checks_the_database_it_actually_connected_to() -> None:
    """A query option can send the driver to another database than the URL path names;
    the guard must judge the database the connection is really on. The other database
    is a throwaway made here, so a broken guard can only ever wipe that."""
    assert URL is not None
    canary = "partscout_guard_canary"
    admin = engine_for(URL).execution_options(isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {canary}"))
        conn.execute(text(f"CREATE DATABASE {canary}"))
    try:
        url = make_url(URL).set(query={"dbname": canary})
        with pytest.raises(RuntimeError, match=f"refusing to wipe database '{canary}'"):
            reset_schema(url.render_as_string(hide_password=False), name_suffix="_test")
    finally:
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {canary} WITH (FORCE)"))
        admin.dispose()


def test_cache_is_bounded(empty_db: Engine) -> None:
    pg = PostgresCatalog(empty_db)
    pg.CACHE_SIZE = 3
    for i in range(10):
        assert pg.get(f"missing-{i}") is None
    assert list(pg._cache) == ["missing-7", "missing-8", "missing-9"]


def test_cache_survives_concurrent_requests(loaded_db: Engine, catalog: MemoryCatalog) -> None:
    """Sync endpoints run on a thread pool, so gets race on the shared cache."""
    pg = PostgresCatalog(loaded_db)
    pg.CACHE_SIZE = 8
    known = [p.id for p in catalog.all()]
    lookups = [known[i % len(known)] if i % 3 else f"missing-{i}" for i in range(600)]
    with ThreadPoolExecutor(max_workers=16) as pool:
        got = list(pool.map(pg.get, lookups))
    assert [p.id if p else None for p in got] == [
        i if not i.startswith("missing-") else None for i in lookups
    ]
    assert len(pg._cache) <= pg.CACHE_SIZE


def test_prune_refuses_an_empty_catalog(loaded_db: Engine, catalog: MemoryCatalog) -> None:
    with pytest.raises(ValueError, match="empty the catalog"):
        load_parts(loaded_db, [], prune=True)
    assert len(PostgresCatalog(loaded_db)) == len(catalog)


def test_prune_at_scale_uses_one_parameter(loaded_db: Engine, catalog: MemoryCatalog) -> None:
    """The keep-list goes over as one array parameter, so 70k ids (more than the 65535
    parameters Postgres allows per statement) still work. Checked without writing 70k
    rows: capture the prune statement, then rerun it with 70k ids and roll back."""
    seed = catalog.all()
    seen: list[tuple[str, Any]] = []

    def capture(conn: Any, cursor: Any, statement: str, params: Any, *_: Any) -> None:
        if statement.lstrip().upper().startswith("DELETE FROM PARTS"):
            seen.append((statement, params))

    event.listen(loaded_db, "before_cursor_execute", capture)
    assert load_parts(loaded_db, seed, prune=True) == 0
    event.remove(loaded_db, "before_cursor_execute", capture)
    assert len(seen) == 1
    statement, params = seen[0]
    assert list(params) == ["ids"] and len(params["ids"]) == len(seed)

    many = [p.id for p in seed] + [f"bulk-{i}" for i in range(70_000)]
    with loaded_db.connect() as conn, conn.begin() as tx:
        assert conn.exec_driver_sql(statement, {"ids": many}).rowcount == 0
        tx.rollback()
    assert len(PostgresCatalog(loaded_db)) == len(seed)
