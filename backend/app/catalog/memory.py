"""The catalog held in memory, loaded from catalog/seed_parts.json.

Used by unit tests and offline evals (no database needed), and by the app when no
DATABASE_URL is set.
"""

import json
from pathlib import Path

from pydantic import TypeAdapter

from app.catalog.base import logic_matches, query_words, search_text
from app.models import Category, InterfaceType, LogicLevel, Part

_parts_adapter = TypeAdapter(list[Part])


def read_parts(path: Path) -> list[Part]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return _parts_adapter.validate_python(raw["parts"])


class MemoryCatalog:
    def __init__(self, parts: list[Part]) -> None:
        self._parts: dict[str, Part] = {}
        for part in parts:
            if part.id in self._parts:
                raise ValueError(f"duplicate part id: {part.id}")
            self._parts[part.id] = part

    @classmethod
    def from_json(cls, path: Path) -> "MemoryCatalog":
        return cls(read_parts(path))

    def __len__(self) -> int:
        return len(self._parts)

    def all(self) -> list[Part]:
        return list(self._parts.values())

    def get(self, part_id: str) -> Part | None:
        return self._parts.get(part_id)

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
        words = query_words(query)
        results: list[Part] = []
        for part in self._parts.values():
            if category is not None and part.category != category:
                continue
            if max_price_usd is not None and part.price_usd > max_price_usd:
                continue
            if logic_level is not None and part.specs.logic_level not in logic_matches(logic_level):
                continue
            if provides is not None and not any(
                i.type == provides for i in part.specs.interfaces_provided
            ):
                continue
            if words:
                haystack = search_text(part)
                if not all(w in haystack for w in words):
                    continue
            results.append(part)
        # A stable sort: equal prices keep catalog order.
        results.sort(key=lambda p: p.price_usd)
        return results[:limit]
