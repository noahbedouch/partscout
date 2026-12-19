"""Load parts into the Postgres catalog.

    uv run python -m app.catalog.load [--path catalog/seed_parts.json] [--prune]

Safe to rerun: parts are upserted by id, so a run updates changed parts and adds new
ones in one transaction. --prune also deletes parts that aren't in the file.
"""

import argparse
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, Text, all_, any_, bindparam, delete, insert, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.catalog.base import search_text
from app.catalog.memory import read_parts
from app.catalog.postgres import engine_for, part_interfaces, parts
from app.config import settings
from app.models import Interface, Part

# Rows per INSERT. Postgres caps a statement at 65535 bound parameters; parts have 9
# columns, so this stays well under it.
BATCH = 2000


def part_row(part: Part, position: int) -> dict[str, Any]:
    return {
        "id": part.id,
        "position": position,
        "name": part.name,
        "manufacturer": part.manufacturer,
        "category": part.category.value,
        "price_usd": part.price_usd,
        "logic_level": part.specs.logic_level.value,
        "search_text": search_text(part),
        "data": part.model_dump(mode="json"),
    }


def interface_rows(part: Part) -> list[dict[str, Any]]:
    rows = []
    for direction, interfaces in (
        ("provided", part.specs.interfaces_provided),
        ("required", part.specs.interfaces_required),
    ):
        for kind, count in _totals(interfaces).items():
            rows.append({"part_id": part.id, "direction": direction, "type": kind, "count": count})
    return rows


def _totals(interfaces: list[Interface]) -> dict[str, int]:
    """One row per interface type: a part listing a type twice gets the sum."""
    totals: dict[str, int] = {}
    for i in interfaces:
        totals[i.type.value] = totals.get(i.type.value, 0) + i.count
    return totals


def _batches(rows: Sequence[dict[str, Any]]) -> Iterator[Sequence[dict[str, Any]]]:
    for start in range(0, len(rows), BATCH):
        yield rows[start : start + BATCH]


def load_parts(engine: Engine, catalog: list[Part], *, prune: bool = False) -> int:
    """Upsert every part (and replace its interfaces) in one transaction. Returns the
    number of parts deleted by prune."""
    if prune and not catalog:
        raise ValueError("refusing to prune with no parts: that would empty the catalog")
    ids = {p.id for p in catalog}
    if len(ids) != len(catalog):
        raise ValueError("duplicate part ids in the catalog file")
    rows = [part_row(p, i) for i, p in enumerate(catalog)]
    iface = [r for p in catalog for r in interface_rows(p)]
    with engine.begin() as conn:
        for batch in _batches(rows):
            stmt = pg_insert(parts).values(list(batch))
            stmt = stmt.on_conflict_do_update(
                index_elements=[parts.c.id],
                set_={c.name: stmt.excluded[c.name] for c in parts.c if c.name != "id"},
            )
            conn.execute(stmt)
        # The id list goes over as one array parameter, so it works at any catalog size
        # (an IN list binds one parameter per id, and Postgres stops at 65535).
        keep = {"ids": sorted(ids)}
        conn.execute(delete(part_interfaces).where(part_interfaces.c.part_id == any_(_IDS)), keep)
        _insert_interfaces(conn, iface)
        pruned = 0
        if prune:
            pruned = conn.execute(delete(parts).where(parts.c.id != all_(_IDS)), keep).rowcount
        # Refresh planner statistics now rather than whenever autovacuum gets to it:
        # right after a bulk load they're stale, and the planner misjudges how many
        # rows a search matches.
        conn.execute(text("ANALYZE parts, part_interfaces"))
    return pruned


_IDS = bindparam("ids", type_=ARRAY(Text))


def _insert_interfaces(conn: Connection, rows: list[dict[str, Any]]) -> None:
    for batch in _batches(rows):
        conn.execute(insert(part_interfaces), list(batch))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--path", type=Path, default=settings.catalog_path)
    parser.add_argument("--prune", action="store_true", help="delete parts not in the file")
    args = parser.parse_args()
    if not settings.database_url:
        raise SystemExit("DATABASE_URL isn't set; see .env.example")
    catalog = read_parts(args.path)
    pruned = load_parts(engine_for(settings.database_url), catalog, prune=args.prune)
    note = f", pruned {pruned}" if args.prune else ""
    print(f"loaded {len(catalog)} parts from {args.path}{note}")


if __name__ == "__main__":
    main()
