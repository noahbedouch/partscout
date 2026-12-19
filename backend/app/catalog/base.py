"""The interface every catalog backend implements, and the matching rules they share."""

from typing import Protocol

from app.models import Category, InterfaceType, LogicLevel, Part


class Catalog(Protocol):
    """Read access to the parts catalog. The agent's tools reach parts only through it,
    which is how "no parts from memory" is enforced."""

    def __len__(self) -> int: ...

    def get(self, part_id: str) -> Part | None: ...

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
        """Every given filter must match; results are cheapest first, ties in catalog
        order. `query` is a keyword match: every word must appear somewhere in the part's
        search text (see search_text)."""
        ...


def search_text(part: Part) -> str:
    """What a keyword query is matched against: name, manufacturer, and description."""
    return f"{part.name} {part.manufacturer} {part.description}".lower()


def query_words(query: str | None) -> list[str]:
    return query.lower().split() if query else []


def logic_matches(wanted: LogicLevel) -> tuple[LogicLevel, ...]:
    """Parts that accept both 3.3V and 5V match either level."""
    return (wanted, LogicLevel.TOLERANT)
