"""Tool definitions exposed to the LLM, and the code that runs them.

Five tools:
  - search_parts      -> Catalog.search, returns compact part summaries
  - get_part          -> Catalog.get, returns one part's full specs
  - check_power       -> a dry run of the verifier's power checks on a draft: errors,
                         warnings, and each supply's peak load against its limit. Not
                         an answer; it only informs the next step.
  - submit_design     -> the agent's final answer: structure checked here, then the
                         verifier (app.verify) checks the engineering
  - report_infeasible -> the other final answer: the catalog can't meet the request.
                         An over-budget claim must hold up arithmetically.

The model never sees the catalog directly; it can only reach parts through these
tools, which is how "no parts from memory" is enforced.
"""

import json
from dataclasses import dataclass
from typing import Any, get_origin

from pydantic import BaseModel, Field, ValidationError, model_validator

from app.catalog import Catalog
from app.models import (
    BOMLine,
    Category,
    Design,
    Infeasibility,
    InterfaceType,
    LogicLevel,
    OutputSetting,
    Part,
    PartQuantity,
    PowerConnection,
    PowerStep,
    SignalConnection,
    Subsystem,
)
from app.verify import power_steps, verify_design
from app.verify.context import DRIVEN_INTERFACES, Context, fmt_ma, is_driven, provided, required
from app.verify.power import check_power, supply_steps

SEARCH_PARTS = "search_parts"
GET_PART = "get_part"
CHECK_POWER = "check_power"
SUBMIT_DESIGN = "submit_design"
REPORT_INFEASIBLE = "report_infeasible"
FINAL_TOOLS = {SUBMIT_DESIGN, REPORT_INFEASIBLE}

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
                                "description": (
                                    "Consumer units served, not pins: each unit gets the "
                                    "count it requires. Omit for all of them."
                                ),
                            },
                        },
                        "required": ["provider", "consumer", "interface"],
                        "additionalProperties": False,
                    },
                },
                "output_settings": {
                    "type": "array",
                    "description": (
                        "The voltage each adjustable output is set to (e.g. an LM2596 buck): "
                        "required for every adjustable output that feeds a load, and not "
                        "allowed on fixed ones. The verifier checks loads against this "
                        "voltage and shows it to the builder, so don't put voltage-setting "
                        "instructions in the notes."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "part_id": {"type": "string"},
                            "output": {
                                "type": "string",
                                "description": "Exact name of the adjustable power output.",
                            },
                            "voltage": {"type": "number", "exclusiveMinimum": 0},
                            "unit": {
                                "type": "integer",
                                "minimum": 1,
                                "description": "Which unit, if the BOM has several. Omit for all.",
                            },
                        },
                        "required": ["part_id", "output", "voltage"],
                        "additionalProperties": False,
                    },
                },
                "notes": {
                    "type": "array",
                    "description": (
                        "Notes the builder needs: level shifting, things to buy elsewhere "
                        "(wire, fasteners, chassis), assembly tips. Power wiring instructions "
                        "are generated from power_connections; don't describe power routing here."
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
    {
        "name": REPORT_INFEASIBLE,
        "description": (
            "Finish without a design when the catalog can't meet the request, instead of "
            "submitting a design that drops or swaps out what the user asked for. Use "
            "over_budget when the parts the request needs cost more than the budget: list "
            "those parts in minimum_parts at the quantities the request needs (only what it "
            "can't do without; the cheapest catalog option for each) and their catalog total "
            "must exceed the budget, which is checked. Use not_in_catalog when a required "
            "kind of part isn't in the catalog after searching for it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "enum": ["over_budget", "not_in_catalog"]},
                "explanation": {
                    "type": "string",
                    "description": "Two or three sentences for the user: why, and what would work.",
                },
                "minimum_parts": {
                    "type": "array",
                    "description": "over_budget only: the parts the request can't do without.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "part_id": {"type": "string"},
                            "quantity": {"type": "integer", "minimum": 1},
                        },
                        "required": ["part_id", "quantity"],
                        "additionalProperties": False,
                    },
                },
                "missing": {
                    "type": "array",
                    "description": "not_in_catalog only: what the catalog doesn't carry.",
                    "items": {"type": "string"},
                },
            },
            "required": ["reason", "explanation"],
            "additionalProperties": False,
        },
    },
]

# check_power takes the same power_connections and output_settings as submit_design.
_SUBMIT_PROPS = next(t for t in TOOLS if t["name"] == SUBMIT_DESIGN)["input_schema"]["properties"]
TOOLS.insert(
    2,
    {
        "name": CHECK_POWER,
        "description": (
            "Dry-run the verifier's power checks on a draft before submitting: voltages, "
            "every part powered, and current. Returns any power errors and warnings, plus "
            "each supply output's peak load against its limit. It finishes nothing and "
            "doesn't count as a submission; submit_design still checks everything. Send the "
            "parts with quantities, power_connections, output_settings, and the motor "
            "driver -> motor signal_connections (dc_motor, stepper), in the same format as "
            "submit_design: motor current is counted through those links."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "bom_lines": {
                    "type": "array",
                    "description": "The draft's parts, one line per distinct part.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "part_id": {"type": "string"},
                            "quantity": {"type": "integer", "minimum": 1},
                        },
                        "required": ["part_id", "quantity"],
                        "additionalProperties": False,
                    },
                },
                "power_connections": _SUBMIT_PROPS["power_connections"],
                "output_settings": _SUBMIT_PROPS["output_settings"],
                "signal_connections": _SUBMIT_PROPS["signal_connections"],
            },
            "required": ["bom_lines", "power_connections"],
            "additionalProperties": False,
        },
    },
)


@dataclass
class ToolOutcome:
    """What running a tool produced. `design` is set only for an accepted submit_design,
    `infeasible` only for an accepted report_infeasible."""

    content: str
    is_error: bool = False
    design: Design | None = None
    infeasible: Infeasibility | None = None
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


class _FinalInput(BaseModel):
    """Final-answer tool input. Models sometimes send a list field as a JSON-encoded
    string instead of a list, either just that list ('[{...}]') or that list with the
    rest of the input spilled in after it ('[{...}], "notes": [...]'). Both are decoded
    rather than bouncing the whole submission. A spill is only taken when every key in
    it is a field of this tool that the input doesn't already have. Anything else is
    left for validation to reject."""

    @model_validator(mode="before")
    @classmethod
    def _decode_list_strings(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        fixed = dict(data)
        for name, field in cls.model_fields.items():
            value = fixed.get(name)
            if get_origin(field.annotation) is not list or not isinstance(value, str):
                continue
            decoded = _json_or_none(value)
            if isinstance(decoded, list):
                fixed[name] = decoded
                continue
            spilled = _json_or_none(f"{{{json.dumps(name)}: {value}}}")
            if not isinstance(spilled, dict) or not isinstance(spilled.get(name), list):
                continue
            extra = spilled.keys() - {name}
            if extra <= cls.model_fields.keys() and not extra & fixed.keys():
                fixed.update(spilled)
        return fixed


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


class _SubmitInput(_FinalInput):
    subsystems: list[Subsystem] = Field(min_length=1)
    bom_lines: list[BOMLine] = Field(min_length=1)
    power_connections: list[PowerConnection] = []
    signal_connections: list[SignalConnection] = []
    output_settings: list[OutputSetting] = []
    notes: list[str] = []


class _DraftLine(BaseModel):
    part_id: str
    quantity: int = Field(ge=1)


class _CheckPowerInput(_FinalInput):
    bom_lines: list[_DraftLine] = Field(min_length=1)
    power_connections: list[PowerConnection] = []
    output_settings: list[OutputSetting] = []
    signal_connections: list[SignalConnection] = []


class _InfeasibleInput(_FinalInput):
    reason: str
    explanation: str = Field(min_length=1)
    minimum_parts: list[PartQuantity] = []
    missing: list[str] = []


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
    if s.logic_supply is not None:
        summary["logic_level_follows"] = s.logic_supply
    if s.power_inputs:
        summary["power_inputs"] = [
            p.model_dump(include={"name", "min_v", "max_v", "optional"}, exclude_defaults=True)
            | {"name": p.name, "min_v": p.min_v, "max_v": p.max_v}
            for p in s.power_inputs
        ]
        if len(s.power_inputs) > 1:
            summary["power_inputs_needed"] = "any one" if s.power_inputs_any_of else "all"
    if s.current_typical_ma is not None:
        summary["current_ma"] = {"typical": s.current_typical_ma, "peak": s.current_peak_ma}
    if s.power_outputs:
        summary["power_outputs"] = [
            o.model_dump(
                include={
                    "name",
                    "min_v",
                    "max_v",
                    "max_current_ma",
                    "capacity_mah",
                    "fed_by",
                    "current_estimated",
                },
                exclude_none=True,
                exclude_defaults=True,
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
        output_settings=args.output_settings,
        notes=args.notes,
        total_cost_usd=round(total, 2),
        budget_usd=budget_usd,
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
    design.power_steps = power_steps(design, catalog)
    return ToolOutcome(
        f"Design accepted and verified. Catalog parts total ${design.total_cost_usd:.2f}.",
        design=design,
        verified=True,
    )


def _check_power(raw: dict[str, Any], catalog: Catalog, project: str) -> ToolOutcome:
    args = _CheckPowerInput.model_validate(raw)
    unknown = [ln.part_id for ln in args.bom_lines if catalog.get(ln.part_id) is None]
    if unknown:
        return ToolOutcome(
            f"Not in the catalog: {', '.join(unknown)}. Use ids from search_parts.",
            is_error=True,
        )
    draft = Design(
        project=project,
        subsystems=[Subsystem(name="draft", purpose="power check")],
        bom_lines=[
            BOMLine(part_id=ln.part_id, quantity=ln.quantity, subsystem="draft", reason="")
            for ln in args.bom_lines
        ],
        power_connections=args.power_connections,
        signal_connections=args.signal_connections,
        output_settings=args.output_settings,
        total_cost_usd=0,
    )
    ctx = Context.build(draft, catalog)
    checker = check_power(ctx)
    # Motor current and motor voltage are checked through driver -> motor links. A motor
    # without one would silently count as drawing nothing, so say so as an error (the
    # signal checks in submit_design reject it too). Only a link from a part that provides
    # the interface the motor needs counts: current is added through drivers only.
    for part in ctx.parts.values():
        if not is_driven(part):
            continue
        linked = sum(
            s.quantity or ctx.qty[part.id]
            for s in args.signal_connections
            if s.consumer == part.id
            and s.interface in DRIVEN_INTERFACES
            and s.provider in ctx.parts
            and provided(ctx.parts[s.provider], s.interface) > 0
            and required(part, s.interface) > 0
        )
        if linked < ctx.qty[part.id]:
            ctx.error(
                "motor_link",
                f"{ctx.qty[part.id] - linked} of {ctx.qty[part.id]} {part.id} have no driver "
                "link, so their current and voltage aren't checked; add the driver -> motor "
                "signal_connection (dc_motor or stepper) from the driver that runs them",
            )
    # One line per distinct finding, as verify_design does.
    unique = {(i.check, i.severity, i.message): i for i in ctx.issues}.values()
    errors = [i for i in unique if i.severity == "error"]
    warnings = [i for i in unique if i.severity == "warning"]
    lines = [
        f"Power check: {len(errors)} error{'s' if len(errors) != 1 else ''}. This is a dry "
        "run; nothing is submitted."
    ]
    if errors:
        lines += ["Errors (submit_design would reject these):"]
        lines += [f"- [{i.check}] {i.message}" for i in errors]
    if warnings:
        lines += ["Warnings:"] + [f"- {i.message}" for i in warnings]
    steps = supply_steps(checker)
    if steps:
        lines += ["Supplies (peak load / limit):"] + [supply_line(st) for st in steps]
    return ToolOutcome("\n".join(lines))


def supply_line(st: PowerStep) -> str:
    """One supply unit in check_power's load table."""
    unit = f" #{st.source_unit}" if st.source_unit is not None else ""
    loads = ", ".join(
        f"{ld.quantity}x {ld.part_id} '{ld.input}'"
        if ld.quantity > 1
        else f"{ld.part_id} '{ld.input}'"
        for ld in st.loads
    )
    share = f" ({st.peak_ma / st.max_ma:.0%})" if st.max_ma else ""
    estimate = ", estimated limit" if st.max_estimated else ""
    return (
        f"- {st.source}{unit} '{st.source_output}' at {st.voltage}: "
        f"{fmt_ma(st.peak_ma)} / {fmt_ma(st.max_ma)}{share}{estimate} -> {loads}"
    )


def _report_infeasible(
    raw: dict[str, Any], catalog: Catalog, budget_usd: float | None
) -> ToolOutcome:
    args = _InfeasibleInput.model_validate(raw)

    def rejected(problem: str) -> ToolOutcome:
        return ToolOutcome(
            f"Infeasibility report rejected: {problem}. Fix the report, or design the project "
            "with submit_design.",
            is_error=True,
        )

    if args.reason == "over_budget":
        if budget_usd is None:
            return rejected("the user gave no budget, so nothing is over it")
        if not args.minimum_parts:
            return rejected("list the parts the request needs in minimum_parts")
        found = {pq.part_id: catalog.get(pq.part_id) for pq in args.minimum_parts}
        unknown = [pid for pid, part in found.items() if part is None]
        if unknown:
            return rejected(f"not in the catalog: {', '.join(unknown)}")
        if len(found) != len(args.minimum_parts):
            return rejected("each part may appear once in minimum_parts")
        prices = {pid: part.price_usd for pid, part in found.items() if part is not None}
        cost = round(sum(prices[pq.part_id] * pq.quantity for pq in args.minimum_parts), 2)
        if cost <= budget_usd:
            return rejected(f"those parts cost ${cost:.2f}, within the ${budget_usd:.2f} budget")
        report = Infeasibility(
            reason="over_budget",
            explanation=args.explanation,
            minimum_parts=args.minimum_parts,
            minimum_cost_usd=cost,
            budget_usd=budget_usd,
        )
        return ToolOutcome(
            f"Report accepted: the required parts cost ${cost:.2f}, over the "
            f"${budget_usd:.2f} budget.",
            infeasible=report,
        )
    if args.reason == "not_in_catalog":
        missing = [m.strip() for m in args.missing if m.strip()]
        if not missing:
            return rejected("say what the catalog is missing in `missing`")
        # Code can't prove an absence, but it can refuse one a keyword search disproves.
        for item in missing:
            hits = catalog.get(item.lower()) or catalog.search(query=item, limit=3)
            if hits:
                matches = [hits.id] if isinstance(hits, Part) else [h.id for h in hits]
                return rejected(
                    f"the catalog has parts matching {item!r}: {', '.join(matches)}; check "
                    "whether they fit, or name what's missing more precisely"
                )
        report = Infeasibility(
            reason="not_in_catalog", explanation=args.explanation, missing=missing
        )
        return ToolOutcome("Report accepted.", infeasible=report)
    return rejected(f"unknown reason {args.reason!r}; use over_budget or not_in_catalog")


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
        if name == CHECK_POWER:
            return _check_power(tool_input, catalog, project)
        if name == SUBMIT_DESIGN:
            return _submit(tool_input, catalog, project, budget_usd)
        if name == REPORT_INFEASIBLE:
            return _report_infeasible(tool_input, catalog, budget_usd)
    except ValidationError as exc:
        return ToolOutcome(_validation_message(exc), is_error=True)
    return ToolOutcome(f"Unknown tool {name!r}.", is_error=True)
