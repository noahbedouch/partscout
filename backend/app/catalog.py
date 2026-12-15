"""Parts catalog queries. The agent's tools call into this.

Phase 1 starts with an in-memory catalog loaded from catalog/seed_parts.json.
A Postgres-backed version with the same methods comes next, so callers won't change.
"""

import json
from pathlib import Path

from pydantic import TypeAdapter

from app.models import Category, InterfaceType, LogicLevel, Part

_parts_adapter = TypeAdapter(list[Part])


class Catalog:
    def __init__(self, parts: list[Part]) -> None:
        self._parts: dict[str, Part] = {}
        for part in parts:
            if part.id in self._parts:
                raise ValueError(f"duplicate part id: {part.id}")
            self._parts[part.id] = part

    @classmethod
    def from_json(cls, path: Path) -> "Catalog":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(_parts_adapter.validate_python(raw["parts"]))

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
        """Filter the catalog. Every given filter must match; results are cheapest first.

        `query` is a plain keyword match (every word must appear in the name,
        manufacturer, or description). Semantic search with pgvector replaces it in phase 3.
        """
        words = query.lower().split() if query else []
        results: list[Part] = []
        for part in self._parts.values():
            if category is not None and part.category != category:
                continue
            if max_price_usd is not None and part.price_usd > max_price_usd:
                continue
            if logic_level is not None and part.specs.logic_level not in (
                logic_level,
                LogicLevel.TOLERANT,
            ):
                continue
            if provides is not None and not any(
                i.type == provides for i in part.specs.interfaces_provided
            ):
                continue
            if words:
                haystack = f"{part.name} {part.manufacturer} {part.description}".lower()
                if not all(w in haystack for w in words):
                    continue
            results.append(part)
        results.sort(key=lambda p: p.price_usd)
        return results[:limit]
