"""Time the Postgres catalog at scale with synthetic parts.

    uv run python -m app.catalog.bench <url> [--parts 100000] [--explain]

Fills the database at <url> with copies of the seed parts (new ids, names and prices),
then times loading, gets and searches, both selective ones and broad ones that match
thousands of rows before the limit. It wipes that database, so the name must end in
_bench. At 100k parts it takes about 500 MB; drop the database afterwards:

    docker compose exec postgres createdb -U partscout partscout_bench
    docker compose exec postgres dropdb -U partscout partscout_bench
"""

import argparse
import random
import statistics
import time
from typing import Any

from sqlalchemy import make_url, text

from app.catalog.load import load_parts
from app.catalog.memory import read_parts
from app.catalog.postgres import PostgresCatalog, engine_for, migrate
from app.config import settings
from app.models import Category, InterfaceType, LogicLevel, Part

CASES: dict[str, dict[str, Any]] = {
    "selective: no match": {"query": "no-such-part"},
    "selective: 'time of flight'": {"query": "time of flight"},
    "selective: sensor under $10": {"category": Category.SENSOR, "max_price_usd": 10},
    "broad: 'sensor'": {"query": "sensor"},
    "broad: 'servo'": {"query": "servo"},
    "broad: provides dc_motor": {"provides": InterfaceType.DC_MOTOR},
    "broad: provides pwm, 3.3V": {"provides": InterfaceType.PWM, "logic_level": LogicLevel.V3_3},
    "broad: no filter": {},
}
WORDS = ["alpha", "bravo", "delta", "omega", "nova", "flux", "pico", "quad"]


def synthetic_parts(n: int) -> list[Part]:
    rng = random.Random(0)
    seed = read_parts(settings.catalog_path)
    return [
        seed[i % len(seed)].model_copy(
            update={
                "id": f"bench-{i}",
                "name": f"{seed[i % len(seed)].name} {rng.choice(WORDS)} {i}",
                "price_usd": round(rng.uniform(0.2, 80), 2),
            }
        )
        for i in range(n)
    ]


def timed_ms(fn: Any, runs: int) -> list[float]:
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        times.append((time.perf_counter() - start) * 1000)
    return times


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--parts", type=int, default=100_000)
    parser.add_argument("--explain", action="store_true", help="print each search's plan")
    args = parser.parse_args()
    name = make_url(args.url).database or ""
    if not name.endswith("_bench"):
        raise SystemExit(f"refusing to wipe database {name!r}: its name must end in _bench")

    engine = engine_for(args.url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    migrate(args.url)
    parts = synthetic_parts(args.parts)
    start = time.perf_counter()
    load_parts(engine, parts)
    print(f"load {args.parts} parts: {time.perf_counter() - start:.1f} s")
    start = time.perf_counter()
    load_parts(engine, parts, prune=True)
    print(f"reload with prune: {time.perf_counter() - start:.1f} s")

    pg = PostgresCatalog(engine)
    last_words = " ".join(parts[-1].name.split()[-2:])  # e.g. "delta 99999": one part
    cases = {f"selective: one part, {last_words!r}": {"query": last_words}, **CASES}
    for label, case in cases.items():
        pg.search(**case)  # warm up
        times = timed_ms(lambda case=case: pg.search(**case, limit=20), 20)
        print(f"{label:36} median {statistics.median(times):6.1f} ms, max {max(times):6.1f} ms")
        if args.explain:
            print(explain(pg, case))

    rng = random.Random(1)
    gets = []
    for i in rng.sample(range(args.parts), min(200, args.parts)):
        pg.clear_cache()
        gets += timed_ms(lambda i=i: pg.get(f"bench-{i}"), 1)
    print(f"{'get, uncached':36} median {statistics.median(gets):6.1f} ms")
    with engine.connect() as conn:
        size = conn.execute(text("SELECT pg_size_pretty(pg_database_size(current_database()))"))
        print(f"database size: {size.scalar_one()}")
    engine.dispose()


def explain(pg: PostgresCatalog, case: dict[str, Any]) -> str:
    """EXPLAIN ANALYZE the statement search() runs."""
    stmt = pg.search_statement(**case, limit=20)
    # render_postcompile expands the logic-level IN list into plain parameters.
    compiled = stmt.compile(pg.engine, compile_kwargs={"render_postcompile": True})
    with pg.engine.connect() as conn:
        rows = conn.exec_driver_sql(f"EXPLAIN (ANALYZE, BUFFERS) {compiled}", compiled.params)
        return "\n".join("    " + r[0] for r in rows)


if __name__ == "__main__":
    main()
