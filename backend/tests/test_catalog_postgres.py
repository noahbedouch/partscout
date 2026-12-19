"""The Postgres catalog against the memory catalog, on a real database.

Skipped unless TEST_DATABASE_URL is set. These tests wipe that database, so they refuse
to run unless its name ends in _test (CI starts one; locally, see the README). Never
point it at the DATABASE_URL the app uses. The agent chooses parts from search results, so the two
backends must agree exactly: same parts, same order.
"""

import itertools
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from sqlalchemy import event, make_url, text

from app.catalog import MemoryCatalog, open_catalog
from app.catalog.load import load_parts
from app.catalog.postgres import PostgresCatalog, engine_for, migrate
from app.config import settings
from app.models import Category, InterfaceType, LogicLevel, Part

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL isn't set")


def reset(url: str) -> None:
    """Drop and recreate everything in the test database."""
    name = make_url(url).database or ""
    if not name.endswith("_test"):
        raise RuntimeError(f"refusing to wipe database {name!r}: its name must end in _test")
    with engine_for(url).begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    migrate(url)


@pytest.fixture(scope="module")
def pg(catalog: MemoryCatalog) -> Iterator[PostgresCatalog]:
    assert URL is not None
    reset(URL)
    pg = PostgresCatalog.connect(URL)
    load_parts(pg.engine, catalog.all())
    yield pg
    pg.engine.dispose()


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


def test_get_is_cached_briefly(catalog: MemoryCatalog) -> None:
    assert URL is not None
    now = [0.0]
    pg = PostgresCatalog(engine_for(URL), clock=lambda: now[0])
    part = catalog.all()[0]
    assert pg.get(part.id) == part
    with pg.engine.begin() as conn:
        conn.execute(
            text("UPDATE parts SET data = jsonb_set(data, '{name}', '\"Renamed\"') WHERE id = :id"),
            {"id": part.id},
        )
    try:
        cached = pg.get(part.id)
        assert cached is not None and cached.name == part.name
        now[0] += PostgresCatalog.CACHE_SECONDS
        fresh = pg.get(part.id)
        assert fresh is not None and fresh.name == "Renamed"
    finally:
        load_parts(pg.engine, catalog.all())
        pg.engine.dispose()


def test_reload_updates_and_prune_removes(catalog: MemoryCatalog) -> None:
    assert URL is not None
    reset(URL)
    engine = engine_for(URL)
    pg = PostgresCatalog(engine)
    seed = catalog.all()
    try:
        load_parts(engine, seed)
        load_parts(engine, seed)  # rerunning changes nothing
        assert len(pg) == len(seed)

        cheaper = seed[0].model_copy(update={"price_usd": 0.01})
        extra = seed[1].model_copy(update={"id": "temporary-part"})
        assert load_parts(engine, [cheaper, *seed[1:], extra]) == 0
        pg.clear_cache()
        got = pg.get(seed[0].id)
        assert got is not None and got.price_usd == 0.01
        assert ids(pg.search(limit=1)) == [seed[0].id]
        assert pg.get("temporary-part") is not None

        assert load_parts(engine, seed, prune=True) == 1
        pg.clear_cache()
        assert pg.get("temporary-part") is None
        assert len(pg) == len(seed)
        with engine.connect() as conn:
            orphans = conn.execute(
                text("SELECT count(*) FROM part_interfaces WHERE part_id = 'temporary-part'")
            ).scalar_one()
        assert orphans == 0  # its interfaces went with it
    finally:
        reset(URL)
        load_parts(engine, seed)
        engine.dispose()


def test_open_catalog_picks_the_backend(
    monkeypatch: pytest.MonkeyPatch, catalog: MemoryCatalog
) -> None:
    assert URL is not None
    monkeypatch.setattr(settings, "database_url", None)
    assert isinstance(open_catalog(), MemoryCatalog)

    monkeypatch.setattr(settings, "database_url", URL)
    opened = open_catalog()
    assert isinstance(opened, PostgresCatalog)
    assert len(opened) == len(catalog)

    reset(URL)
    try:
        with pytest.raises(RuntimeError, match="empty"):
            open_catalog()
    finally:
        load_parts(engine_for(URL), catalog.all())


def test_reset_refuses_a_database_not_named_for_tests() -> None:
    with pytest.raises(RuntimeError, match="refusing to wipe"):
        reset("postgresql://user:pw@localhost:5432/partscout")


def test_cache_is_bounded(catalog: MemoryCatalog) -> None:
    assert URL is not None
    pg = PostgresCatalog(engine_for(URL))
    pg.CACHE_SIZE = 3
    try:
        for i in range(10):
            assert pg.get(f"missing-{i}") is None
        assert list(pg._cache) == ["missing-7", "missing-8", "missing-9"]
    finally:
        pg.engine.dispose()


def test_cache_survives_concurrent_requests(catalog: MemoryCatalog) -> None:
    """Sync endpoints run on a thread pool, so gets race on the shared cache."""
    assert URL is not None
    pg = PostgresCatalog(engine_for(URL))
    pg.CACHE_SIZE = 8
    known = [p.id for p in catalog.all()]
    lookups = [known[i % len(known)] if i % 3 else f"missing-{i}" for i in range(600)]
    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            got = list(pool.map(pg.get, lookups))
        assert [p.id if p else None for p in got] == [
            i if not i.startswith("missing-") else None for i in lookups
        ]
        assert len(pg._cache) <= pg.CACHE_SIZE
    finally:
        pg.engine.dispose()


def test_prune_refuses_an_empty_catalog(catalog: MemoryCatalog) -> None:
    assert URL is not None
    engine = engine_for(URL)
    try:
        with pytest.raises(ValueError, match="empty the catalog"):
            load_parts(engine, [], prune=True)
        assert len(PostgresCatalog(engine)) == len(catalog)
    finally:
        engine.dispose()


def test_prune_at_scale_uses_one_parameter(catalog: MemoryCatalog) -> None:
    """The keep-list goes over as one array parameter, so 70k ids (more than the 65535
    parameters Postgres allows per statement) still work. Checked without writing 70k
    rows: capture the prune statement, then rerun it with 70k ids and roll back."""
    assert URL is not None
    engine = engine_for(URL)
    seed = catalog.all()
    seen: list[tuple[str, Any]] = []

    def capture(conn: Any, cursor: Any, statement: str, params: Any, *_: Any) -> None:
        if statement.lstrip().upper().startswith("DELETE FROM PARTS"):
            seen.append((statement, params))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert load_parts(engine, seed, prune=True) == 0
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(seen) == 1
    statement, params = seen[0]
    assert list(params) == ["ids"] and len(params["ids"]) == len(seed)

    many = [p.id for p in seed] + [f"bulk-{i}" for i in range(70_000)]
    try:
        with engine.connect() as conn, conn.begin() as tx:
            assert conn.exec_driver_sql(statement, {"ids": many}).rowcount == 0
            tx.rollback()
        assert len(PostgresCatalog(engine)) == len(seed)
    finally:
        engine.dispose()
