"""The catalog held in memory, loaded from catalog/seed_parts.json.

Used by unit tests and offline evals (no database needed), and by the app when no
DATABASE_URL is set.
"""

from pathlib import Path

from app.catalog.base import logic_matches, query_words, read_parts, search_text
from app.models import Category, InterfaceType, LogicLevel, Part


class MemoryCatalog:
    """The catalog held in memory. Treat the parts it returns as read-only: like the
    Postgres catalog's search_text column, each part's search text is built once, when
    the catalog is, so editing a part in place wouldn't change what a search finds.
    (Tests that need a changed part build a new catalog.)"""

    def __init__(self, parts: list[Part]) -> None:
        self._parts: dict[str, Part] = {}
        self._search_text: dict[str, str] = {}
        for part in parts:
            if part.id in self._parts:
                raise ValueError(f"duplicate part id: {part.id}")
            self._parts[part.id] = part
            self._search_text[part.id] = search_text(part)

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
            if words and not all(w in self._search_text[part.id] for w in words):
                continue
            results.append(part)
        # A stable sort: equal prices keep catalog order.
        results.sort(key=lambda p: p.price_usd)
        return results[:limit]
