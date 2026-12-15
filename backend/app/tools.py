"""Tool definitions exposed to the LLM, and the code that runs them.

Three tools:
  - search_parts   -> Catalog.search, returns compact part summaries
  - get_part       -> Catalog.get, returns one part's full specs
  - submit_design  -> the agent's final answer: structure checked here, then the
                      verifier (app.verify) checks the engineering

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
    PowerConnection,
    SignalConnection,
    Subsystem,
)
from app.verify import verify_design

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
            "Submit the finished design, including how it is wired. A verifier checks voltages, "
            "current budget, interfaces, logic levels, and budget against catalog specs. If it "
            "finds errors you'll get the list; fix all of them and submit again. Every part_id "
            "must come from catalog results, and power input/output names must match the "
            "catalog exactly."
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
                "power_connections": {
                    "type": "array",
                    "description": (
                        "The power tree: each entry feeds one part's power input from another "
                        "part's power output (battery -> regulator, regulator -> servos, board "
                        "3.3V pin -> sensor). Every power input of every part needs a source, "
                        "except motors on a motor driver: they draw through the driver, so "
                        "power the driver's motor supply instead. On boards with several inputs "
                        "(USB or VIN) one is enough."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "source": {"type": "string", "description": "Part id supplying power."},
                            "source_output": {
                                "type": "string",
                                "description": "Exact name of the source's power output.",
                            },
                            "source_unit": {
                                "type": "integer",
                                "minimum": 1,
                                "description": (
                                    "Which unit of the source feeds this, when the BOM has "
                                    "more than one (1 = first). Each unit is checked against "
                                    "its own current limit."
                                ),
                            },
                            "load": {"type": "string", "description": "Part id being powered."},
                            "load_input": {
                                "type": "string",
                                "description": "Exact name of the load's power input.",
                            },
                            "quantity": {
                                "type": "integer",
                                "minimum": 1,
                                "description": (
                                    "How many units of the load this feeds. Omit for all of "
                                    "them; use it to split loads across several sources."
                                ),
                            },
                        },
                        "required": ["source", "source_output", "load", "load_input"],
                        "additionalProperties": False,
                    },
                },
                "signal_connections": {
                    "type": "array",
                    "description": (
                        "Which part provides each interface a part requires: controller pwm -> "
                        "motor driver, servo driver pwm -> servos, controller i2c -> sensor, motor "
                        "driver dc_motor -> motors. Every required interface needs a provider."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "provider": {"type": "string", "description": "Part id providing."},
                            "consumer": {"type": "string", "description": "Part id using it."},
                            "interface": {
                                "type": "string",
                                "enum": [i.value for i in InterfaceType],
                            },
                            "quantity": {
                                "type": "integer",
                                "minimum": 1,
                                "description": "Consumer units served. Omit for all of them.",
                            },
                        },
                        "required": ["provider", "consumer", "interface"],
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
            "required": [
                "subsystems",
                "bom_lines",
                "power_connections",
                "signal_connections",
                "notes",
            ],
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
    verified: bool = False  # the verifier ran on this submission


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
    power_connections: list[PowerConnection] = []
    signal_connections: list[SignalConnection] = []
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
        summary["power_inputs"] = [
            {"name": p.name, "min_v": p.min_v, "max_v": p.max_v} for p in s.power_inputs
        ]
        if len(s.power_inputs) > 1:
            summary["power_inputs_needed"] = "any one" if s.power_inputs_any_of else "all"
    if s.current_typical_ma is not None:
        summary["current_ma"] = {"typical": s.current_typical_ma, "peak": s.current_peak_ma}
    if s.power_outputs:
        summary["power_outputs"] = [
            o.model_dump(
                include={"name", "min_v", "max_v", "max_current_ma", "capacity_mah"},
                exclude_none=True,
            )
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


def _submit(
    raw: dict[str, Any], catalog: Catalog, project: str, budget_usd: float | None
) -> ToolOutcome:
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
        power_connections=args.power_connections,
        signal_connections=args.signal_connections,
        notes=args.notes,
        total_cost_usd=round(total, 2),
    )
    issues = verify_design(design, catalog, budget_usd)
    errors = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warning"]
    if errors:
        lines = [f"- [{i.check}] {i.message}" for i in errors]
        if warnings:
            lines += ["Warnings (no action needed):"] + [f"- {i.message}" for i in warnings]
        return ToolOutcome(
            "Design failed verification. Fix every error, then call submit_design again "
            "with the complete design:\n" + "\n".join(lines),
            is_error=True,
            verified=True,
        )
    design.warnings = warnings
    return ToolOutcome(
        f"Design accepted and verified. Total ${design.total_cost_usd:.2f}.",
        design=design,
        verified=True,
    )


def execute_tool(
    name: str,
    tool_input: dict[str, Any],
    catalog: Catalog,
    *,
    project: str,
    budget_usd: float | None = None,
) -> ToolOutcome:
    """Run one tool call. Bad input becomes an error result the model can read and fix."""
    try:
        if name == SEARCH_PARTS:
            return _search(tool_input, catalog)
        if name == GET_PART:
            return _get_part(tool_input, catalog)
        if name == SUBMIT_DESIGN:
            return _submit(tool_input, catalog, project, budget_usd)
    except ValidationError as exc:
        return ToolOutcome(_validation_message(exc), is_error=True)
    return ToolOutcome(f"Unknown tool {name!r}.", is_error=True)
