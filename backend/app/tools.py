"""Tool definitions exposed to the LLM.

Planned tools:
  - search_parts(category, filters)              -> calls Catalog.search
  - get_part(id)                                 -> calls Catalog.get
  - submit_design(subsystems, bom_lines, notes)  -> structured final answer
"""

from typing import Any

from app.catalog import Catalog

TOOLS: list[dict[str, Any]] = []


def execute_tool(name: str, tool_input: dict[str, Any], catalog: Catalog) -> str:
    raise NotImplementedError(f"tool {name!r} not implemented yet")
