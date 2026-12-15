"""Tool definitions exposed to the LLM, and the code that runs them.

Three tools:
  - search_parts   -> Catalog.search, returns compact part summaries
  - get_part       -> Catalog.get, returns one part's full specs
  - submit_design  -> the agent's final answer, validated here before it's accepted

The model never sees the catalog directly; it can only reach parts through these
tools, which is how "no parts from memory" is enforced.
"""

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from app.catalog import Catalog
from app.models import (
    BOMLine,
    Category,
    Design,
    InterfaceType,
    LogicLevel,
    Part,
    Subsystem,
)

SEARCH_PARTS = "search_parts"
GET_PART = "get_part"
SUBMIT_DESIGN = "submit_design"

TOOLS: list[dict[str, Any]] = [
    {
        "name": SEARCH_PARTS,
        "description": (
            "Search the parts catalog. All filters are optional and combined with AND; "
            "results are sorted cheapest first. Returns a summary of each match: id, name, "
            "price, power inputs, logic level, current draw, and interfaces. Use this to find "
            "candidates for each subsystem; it is the only way to discover parts."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": [c.value for c in Category],
                    "description": "Restrict to one part category.",
                },
                "query": {
                    "type": "string",
                    "description": (
                        "Keywords that must all appear in the part's name, manufacturer, or "
                        "description, e.g. 'time of flight' or 'metal gear'. Keep it short."
                    ),
                },
                "max_price_usd": {"type": "number", "description": "Maximum unit price."},
                "logic_level": {
                    "type": "string",
                    "enum": [LogicLevel.V3_3.value, LogicLevel.V5.value],
                    "description": (
                        "Only parts compatible with this logic level (parts that accept "
                        "both 3.3V and 5V always match)."
                    ),
                },
                "provides": {
                    "type": "string",
                    "enum": [i.value for i in InterfaceType],
                    "description": "Only parts that provide this interface, e.g. 'dc_motor'.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": GET_PART,
        "description": (
            "Get the full record for one part by id, including every spec, attribute, power "
            "output, and the product URL. Use it when a search summary isn't enough to decide."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"part_id": {"type": "string", "description": "Catalog part id."}},
            "required": ["part_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": SUBMIT_DESIGN,
        "description": (
            "Submit the finished design. Call this exactly once, when every subsystem has its "
            "parts. Every part_id must come from catalog results. If the submission has "
            "problems, you'll get an error listing them; fix them and submit again."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "subsystems": {
                    "type": "array",
                    "description": "The functional blocks of the project, e.g. power, control.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "purpose": {"type": "string"},
                        },
                        "required": ["name", "purpose"],
                        "additionalProperties": False,
                    },
                },
                "bom_lines": {
                    "type": "array",
                    "description": "One line per distinct part.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "part_id": {"type": "string"},
                            "quantity": {"type": "integer", "minimum": 1},
                            "subsystem": {
                                "type": "string",
                                "description": "Name of the subsystem this part belongs to.",
                            },
                            "reason": {
                                "type": "string",
                                "description": "One or two sentences on why this part.",
                            },
                        },
                        "required": ["part_id", "quantity", "subsystem", "reason"],
                        "additionalProperties": False,
                    },
                },
                "notes": {
                    "type": "array",
                    "description": (
                        "Wiring notes and warnings the builder needs: power routing, level "
                        "shifting, things to buy elsewhere (wire, fasteners, chassis)."
                    ),
                    "items": {"type": "string"},
                },
            },
            "required": ["subsystems", "bom_lines", "notes"],
            "additionalProperties": False,
        },
    },
]


@dataclass
class ToolOutcome:
    """What running a tool produced. `design` is set only for an accepted submit_design."""

    content: str
    is_error: bool = False
    design: Design | None = None


class _SearchInput(BaseModel):
    category: Category | None = None
    query: str | None = None
    max_price_usd: float | None = Field(default=None, gt=0)
    logic_level: LogicLevel | None = None
    provides: InterfaceType | None = None
    limit: int = Field(default=10, ge=1, le=25)


class _GetPartInput(BaseModel):
    part_id: str


class _SubmitInput(BaseModel):
    subsystems: list[Subsystem] = Field(min_length=1)
    bom_lines: list[BOMLine] = Field(min_length=1)
    notes: list[str] = []


def summarize_part(part: Part) -> dict[str, Any]:
    """The compact view the model sees in search results. Leaves out URLs and long text."""
    s = part.specs
    summary: dict[str, Any] = {
        "id": part.id,
        "name": part.name,
        "category": part.category.value,
        "price_usd": part.price_usd,
        "logic_level": s.logic_level.value,
    }
    if s.power_inputs:
        summary["power_inputs"] = [f"{p.name}: {p.min_v}-{p.max_v}V" for p in s.power_inputs]
    if s.current_typical_ma is not None:
        summary["current_ma"] = {"typical": s.current_typical_ma, "peak": s.current_peak_ma}
    if s.power_outputs:
        summary["power_outputs"] = [
            f"{o.name}: {o.min_v}-{o.max_v}V up to {o.max_current_ma}mA"
            + (f", {o.capacity_mah}mAh" if o.capacity_mah else "")
            for o in s.power_outputs
        ]
    if s.interfaces_provided:
        summary["provides"] = {i.type.value: i.count for i in s.interfaces_provided}
    if s.interfaces_required:
        summary["requires"] = {i.type.value: i.count for i in s.interfaces_required}
    summary["description"] = part.description
    return summary


def _validation_message(exc: ValidationError) -> str:
    problems = [f"{'.'.join(str(x) for x in e['loc'])}: {e['msg']}" for e in exc.errors()]
    return "Invalid input: " + "; ".join(problems)


def _search(raw: dict[str, Any], catalog: Catalog) -> ToolOutcome:
    args = _SearchInput.model_validate(raw)
    parts = catalog.search(
        category=args.category,
        query=args.query,
        max_price_usd=args.max_price_usd,
        logic_level=args.logic_level,
        provides=args.provides,
        limit=args.limit,
    )
    if not parts:
        return ToolOutcome("No parts matched. Try fewer filters or different keywords.")
    return ToolOutcome(json.dumps([summarize_part(p) for p in parts]))


def _get_part(raw: dict[str, Any], catalog: Catalog) -> ToolOutcome:
    args = _GetPartInput.model_validate(raw)
    part = catalog.get(args.part_id)
    if part is None:
        return ToolOutcome(
            f"No part with id {args.part_id!r}. Use search_parts to find valid ids.",
            is_error=True,
        )
    return ToolOutcome(part.model_dump_json(exclude_none=True))


def _submit(raw: dict[str, Any], catalog: Catalog, project: str) -> ToolOutcome:
    args = _SubmitInput.model_validate(raw)
    problems: list[str] = []
    subsystem_names = {s.name for s in args.subsystems}
    seen: set[str] = set()
    total = 0.0
    for line in args.bom_lines:
        part = catalog.get(line.part_id)
        if part is None:
            problems.append(f"part_id {line.part_id!r} is not in the catalog")
        else:
            total += part.price_usd * line.quantity
        if line.subsystem not in subsystem_names:
            problems.append(
                f"bom line {line.part_id!r} names subsystem {line.subsystem!r}, "
                f"which isn't in subsystems {sorted(subsystem_names)}"
            )
        if line.part_id in seen:
            problems.append(f"part_id {line.part_id!r} appears on more than one bom line")
        seen.add(line.part_id)
    if problems:
        return ToolOutcome(
            "Design rejected. Fix these and call submit_design again:\n- " + "\n- ".join(problems),
            is_error=True,
        )
    design = Design(
        project=project,
        subsystems=args.subsystems,
        bom_lines=args.bom_lines,
        notes=args.notes,
        total_cost_usd=round(total, 2),
    )
    return ToolOutcome(f"Design accepted. Total ${design.total_cost_usd:.2f}.", design=design)


def execute_tool(
    name: str, tool_input: dict[str, Any], catalog: Catalog, *, project: str
) -> ToolOutcome:
    """Run one tool call. Bad input becomes an error result the model can read and fix."""
    try:
        if name == SEARCH_PARTS:
            return _search(tool_input, catalog)
        if name == GET_PART:
            return _get_part(tool_input, catalog)
        if name == SUBMIT_DESIGN:
            return _submit(tool_input, catalog, project)
    except ValidationError as exc:
        return ToolOutcome(_validation_message(exc), is_error=True)
    return ToolOutcome(f"Unknown tool {name!r}.", is_error=True)
