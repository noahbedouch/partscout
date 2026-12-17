"""Power checks: wiring references, voltage compatibility, every part powered, current budget.

The agent declares a power tree (which output feeds which input). We walk it from
the loads up: each source must cover the worst-case (peak) current of everything
downstream. Supplies are checked one unit at a time: when the BOM has two of a
regulator, each connection names the unit (source_unit) it comes from, because a
load can't share its current across two separate supplies. A step-down regulator's
input current is its output power divided by the input voltage and efficiency, so a
5V 4A load on a 7.4V battery draws ~3A.

Pass-through outputs (a PCA9685's servo headers, fed by its V+ terminal) carry
whatever feeds their input: their voltage comes from that supply, and their load is
drawn through that input, so one rail can't be fed by two supplies.

Adjustable outputs (an LM2596 buck) run at the voltage the design sets in
output_settings. That one number is what the checks use and what the builder is told
to dial in, so the verifier, the notes, and the UI can't disagree about it.
"""

import re
from dataclasses import dataclass

from app.catalog import Catalog
from app.models import (
    Category,
    Design,
    Part,
    PowerConnection,
    PowerInput,
    PowerLoad,
    PowerOutput,
    PowerStep,
)
from app.verify.context import (
    DRIVEN_INTERFACES,
    Context,
    find_input,
    find_output,
    fmt_ma,
    fmt_v,
    is_driven,
)

SWITCHING = {"buck", "boost", "buck-boost"}
DEFAULT_EFFICIENCY = 0.85
MIN_RUNTIME_MINUTES = 15
# Notes that tell the builder to join supply outputs: "wire both regulators in
# parallel", "tie the 5V outputs together", "join both regulator outputs". A text
# heuristic, checked per clause; the dependable wiring is the generated power_steps.
CLAUSE_BREAK = re.compile(r"(?<!\d)\.|\.(?!\d)|[;()\n]")  # keeps "3.3V" whole
PARALLEL = re.compile(r"\bparallel\b", re.IGNORECASE)
# "in parallel" joins supplies only when the clause names more than one: plural supplies
# or outputs ("both regulators in parallel"), or one supply paralleled with another ("the
# buck in parallel with the UBEC"). "Powered from the 5V output in parallel with the Uno"
# is loads sharing one supply, which the connections already check.
SEVERAL_SUPPLIES = re.compile(
    r"\b(?:regulators|bucks|supplies|ubecs|packs|batteries|outputs|rails)\b"
    r"|\bparallel\s+with\b[^,;]*?\b(?:regulator|buck|supply|ubec|pack|battery|output|rail)s?\b",
    re.IGNORECASE,
)
TOGETHER = re.compile(
    r"\b(?:tie|tied|ties|tying|connect\w*|wire[ds]?|join\w*|combin\w*|bridg\w*|merg\w*|"
    r"short\w*)\b.*\b(?:together\b|same\s+(?:rail|terminal|header|bus|node|v\+))",
    re.IGNORECASE,
)
JOIN_OUTPUTS = re.compile(
    r"\b(?:join\w*|combin\w*|bridg\w*|merg\w*|short\w*)\b.*\boutputs\b", re.IGNORECASE
)
SUPPLY_WORDS = re.compile(
    r"\b(?:regulators?|supply|supplies|outputs?|rails?|vout|batter(?:y|ies)|packs?|ubecs?|bucks?)\b",
    re.IGNORECASE,
)
# What makes a tie about power rather than ground: it names outputs or a rail.
OUTPUT_WORDS = re.compile(r"\b(?:outputs?|rails?|vout)\b|\bv\+", re.IGNORECASE)
GROUND_WORDS = re.compile(r"\b(?:grounds?|gnd)\b", re.IGNORECASE)
# A note routing power through a board's pass-through rail ("through the PCA9685's servo
# supply terminal block").
RAIL_WORDS = re.compile(
    r"\b(?:terminal|servo rail|servo supply|header rail)\b|\bv\+", re.IGNORECASE
)
# A note saying a rail stays empty ("the V+ terminal is left unused", "nothing is
# connected to the servo terminal", "servos are not powered through the V+ rail").
RAIL_UNUSED = re.compile(
    r"\b(?:unused|unconnected|disconnected|unpowered|empty)\b"
    # "not powered directly" says the opposite: power does go through the rail.
    r"|\bnot\s+(?:be\s+)?(?:used|connected|wired|powered|fed|driven|supplied|sourced|drawn"
    r"|taken|routed)\b(?!\s+(?:directly|straight))"
    r"|\b(?:nothing|no\s+(?:wires?|power|supply|connection))\b[^.;]*?"
    r"\b(?:to|on|into|connects?|connected|goes)\b"
    # "the servos are not driven from the V+ rail", "not taken from the terminal".
    r"|\bnot\s+(?:\w+\s+){0,2}?(?:through|via|from)\b"
    # "straight from the regulators, not the V+ terminal": a fragment that is only a
    # negated mention of the rail ("not (from) the ...").
    r"|^\s*(?:and\s+|but\s+)?not\s+(?:from\s+|on\s+|to\s+)?(?:the|its|a|any)\b"
    # "do not connect anything to the V+ terminal", but not "don't power them directly".
    r"|\b(?:do not|don't|never|must not|should not|shouldn't)\s+(?:\w+\s+){0,3}?"
    r"(?:connect|wire|plug|feed|power|attach|run|put)\w*\b(?!.*\b(?:directly|straight)\b)",
    re.IGNORECASE,
)
# Where a clause turns to another subject: "leave unused channels disconnected | while
# powering servos through the V+ terminal". Unused-wording counts only in the fragment
# that names the rail.
FRAGMENT_BREAK = re.compile(
    r",|\b(?:while|whereas|but|and|because|since|so|then|instead)\b", re.IGNORECASE
)
PLURAL_SUPPLIES = re.compile(
    r"\b(?:regulators|bucks|supplies|ubecs|packs|batteries)\b", re.IGNORECASE
)
# A prohibition right before the joining verb ("do not wire them in parallel"), not a
# reason elsewhere in the sentence ("to avoid brownouts, wire them in parallel").
NEGATION = re.compile(
    r"\b(?:do not|don't|never|avoid|must not|should not|shouldn't|no need to)\s+"
    r"(?:\w+\s+){0,2}?(?:wir|ti|ty|connect|join|combin|bridg|merg|short|parallel|put|run)\w*",
    re.IGNORECASE,
)


def joins_supplies(clause: str) -> bool:
    """Does this clause tell the builder to join power outputs together?"""
    if not SUPPLY_WORDS.search(clause) or NEGATION.search(clause):
        return False
    if PARALLEL.search(clause) and SEVERAL_SUPPLIES.search(clause):
        return True
    if JOIN_OUTPUTS.search(clause):
        return True
    if TOGETHER.search(clause):
        # "Tie all the grounds together" is good practice; it's only pooling when the
        # clause is about outputs, rails, or voltages too.
        return not GROUND_WORDS.search(clause) or bool(OUTPUT_WORDS.search(clause))
    return False


# "set the LM2596 to 5.5V", "adjust it to 12 V": a voltage someone is told to dial in.
SET_TO_VOLTS = re.compile(
    r"\b(?:set|adjust|trim|dial|tune)\w*\b[^.;]*?\bto\s+\d+(?:\.\d+)?\s*v\b", re.IGNORECASE
)
USABLE_BATTERY_FRACTION = 0.8
# Share of an estimated (unrated) current limit a peak can reach before it's flagged as
# too close. Peaks already assume every motor and servo stalls at once, so this warns
# rather than rejects.
ESTIMATE_MARGIN = 0.8


@dataclass
class Edge:
    conn: PowerConnection
    source: Part
    output: PowerOutput
    load: Part
    input: PowerInput
    source_unit: int  # which unit of the source (1-based) feeds this connection

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.source.id, self.output.name, self.source_unit)


@dataclass
class Draw:
    typical: float = 0.0
    peak: float = 0.0

    def add(self, other: "Draw", scale: float = 1.0) -> None:
        self.typical += other.typical * scale
        self.peak += other.peak * scale


class PowerChecker:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.edges: list[Edge] = []
        # Connections from a multi-unit source with no source_unit. They get one error
        # asking for the unit and stay out of voltage and current checks, but still count
        # as wiring, so the same mistake isn't reported again as unpowered parts or an
        # unused rail.
        self.unassigned: list[Edge] = []
        # Connections already rejected for naming an output or input the part doesn't
        # have: (load id, load input if it exists, units). Coverage counts them as
        # attempted feeds, so a typo isn't reported again as an unpowered part.
        self.misnamed: list[tuple[str, PowerInput | None, int]] = []
        # (source id, output name, unit) -> volts that output runs at
        self.set_voltage: dict[tuple[str, str, int], float] = {}
        self._output_load: dict[tuple[str, str, int], Draw] = {}
        # (source id, output name, unit) -> volts the design sets an adjustable output to
        self.settings: dict[tuple[str, str, int], float] = {}

    # ---- wiring ---------------------------------------------------------------

    def resolve_edges(self) -> None:
        ctx = self.ctx
        # source id -> (1-based row in power_connections, connection) missing source_unit
        no_unit: dict[str, list[tuple[int, PowerConnection]]] = {}
        for row, c in enumerate(ctx.design.power_connections, 1):
            source, load = ctx.parts.get(c.source), ctx.parts.get(c.load)
            if source is None or load is None:
                missing = c.source if source is None else c.load
                ctx.error("power_wiring", f"power connection uses {missing!r}, not on the BOM")
                continue
            output = find_output(source, c.source_output)
            inp = find_input(load, c.load_input)
            if output is None or inp is None:
                units = c.quantity or ctx.qty[load.id]
                self.misnamed.append((load.id, inp, units))
            if output is None:
                names = [o.name for o in source.specs.power_outputs]
                ctx.error(
                    "power_wiring",
                    f"{source.id} has no power output {c.source_output!r}"
                    + (f"; its outputs are {names}" if names else "; it can't supply power"),
                )
                continue
            if inp is None:
                names = [i.name for i in load.specs.power_inputs]
                ctx.error(
                    "power_wiring",
                    f"{load.id} has no power input {c.load_input!r}"
                    + (f"; its inputs are {names}" if names else "; it takes no power"),
                )
                continue
            if is_driven(load):
                ctx.warn(
                    "power_wiring",
                    f"{load.id} gets power through its motor driver; ignored the direct "
                    f"connection from {source.id}",
                )
                continue
            if c.quantity is not None and c.quantity > ctx.qty[load.id]:
                ctx.error(
                    "power_wiring",
                    f"power connection feeds {c.quantity} {load.id} but the BOM has only "
                    f"{ctx.qty[load.id]}",
                )
                continue
            unit = self._source_unit(c, source)
            if unit is not None:
                self.edges.append(Edge(c, source, output, load, inp, unit))
            elif c.source_unit is None:
                self.unassigned.append(Edge(c, source, output, load, inp, 0))
                no_unit.setdefault(source.id, []).append((row, c))
        for source_id, rows in no_unit.items():
            count = ctx.qty[source_id]
            listed = "; ".join(
                f"#{row} {c.source} '{c.source_output}' -> "
                + (f"{c.quantity}x " if c.quantity else "")
                + f"{c.load} '{c.load_input}'"
                for row, c in rows
            )
            ctx.error(
                "power_wiring",
                f"the BOM has {count} {source_id}; set source_unit (1-{count}), the unit each "
                f"comes from, on these power_connections out of it: {listed}. One load unit "
                "can't draw from two separate supplies.",
            )

    def _source_unit(self, c: PowerConnection, source: Part) -> int | None:
        count = self.ctx.qty[source.id]
        if c.source_unit is None:
            # Several units and no unit given: resolve_edges reports these together.
            return 1 if count == 1 else None
        if c.source_unit > count:
            self.ctx.error(
                "power_wiring",
                f"source_unit {c.source_unit} for {source.id}, but the BOM has only {count}",
            )
            return None
        return c.source_unit

    @property
    def wiring(self) -> list[Edge]:
        """Every connection that names real parts, including ones still missing a unit."""
        return self.edges + self.unassigned

    def name(self, source: Part, unit: int) -> str:
        return f"{source.id} #{unit}" if self.ctx.qty[source.id] > 1 else source.id

    def units(self, edge: Edge) -> int:
        return edge.conn.quantity or self.ctx.qty[edge.load.id]

    # ---- adjustable output settings -------------------------------------------------

    def resolve_settings(self) -> None:
        ctx = self.ctx
        for st in ctx.design.output_settings:
            part = ctx.parts.get(st.part_id)
            if part is None:
                ctx.error("output_setting", f"output setting for {st.part_id!r}, not on the BOM")
                continue
            out = find_output(part, st.output)
            if out is None:
                names = [o.name for o in part.specs.power_outputs]
                ctx.error(
                    "output_setting", f"{part.id} has no power output {st.output!r}; it has {names}"
                )
                continue
            if not self.adjustable(part, out):
                ctx.error(
                    "output_setting",
                    f"{part.id} '{out.name}' is fixed at {fmt_v(out.min_v, out.max_v)}; remove "
                    "its output setting",
                )
                continue
            count = ctx.qty[part.id]
            if st.unit is not None and st.unit > count:
                ctx.error(
                    "output_setting",
                    f"output setting for {part.id} unit {st.unit}, but the BOM has only {count}",
                )
                continue
            if not out.min_v <= st.voltage <= out.max_v:
                ctx.error(
                    "output_setting",
                    f"{part.id} '{out.name}' can be set to {fmt_v(out.min_v, out.max_v)}, "
                    f"not {st.voltage:g}V",
                )
                continue
            for unit in [st.unit] if st.unit is not None else range(1, count + 1):
                key = (part.id, out.name, unit)
                if key in self.settings:
                    ctx.error(
                        "output_setting",
                        f"{self.name(part, unit)} '{out.name}' has more than one output setting",
                    )
                self.settings[key] = st.voltage

    def check_note_pooling(self) -> None:
        """The verifier checks every supply unit on its own, with the loads its
        connections give it. A note telling the builder to join supply outputs would
        wire something nobody checked (two regulators fighting, a load drawing from
        both), so it's rejected. This is a text heuristic; the dependable wiring is the
        generated power_steps."""
        for note in self.ctx.design.notes:
            for clause in CLAUSE_BREAK.split(note):
                if joins_supplies(clause):
                    self.ctx.error(
                        "power_wiring",
                        f"a note tells the builder to join power outputs ({clause.strip()!r}); "
                        "each supply only feeds what its power_connections say, so drop "
                        "power routing from the notes",
                    )
                    break

    def check_note_rails(self) -> None:
        """Notes about a board's pass-through rail (a servo driver's V+ terminal) must
        agree with the checked wiring. Rejected: routing power through a rail the design
        leaves unused, calling a used rail unused, and several supplies on a rail at all
        (one rail takes one supply), e.g. "the two bucks feed the servos through the
        PCA9685's terminal block". Saying an unused rail is unused is fine."""
        for pid, part in self.ctx.parts.items():
            if not any(o.fed_by is not None for o in part.specs.power_outputs):
                continue
            used = any(e.source.id == pid and e.output.fed_by is not None for e in self.wiring)
            names = {part.id, part.mpn.split()[0].lower()}
            names |= {
                w.strip("()").lower() for w in part.name.split() if any(c.isdigit() for c in w)
            }
            for note in self.ctx.design.notes:
                for clause in CLAUSE_BREAK.split(note):
                    if not (any(n in clause.lower() for n in names) and RAIL_WORDS.search(clause)):
                        continue
                    rail_bits = [f for f in FRAGMENT_BREAK.split(clause) if RAIL_WORDS.search(f)]
                    # Every mention of the rail says it stays empty. (A fragment can lose
                    # the rail word to the split; then fall back to the whole clause.)
                    says_unused = (
                        all(RAIL_UNUSED.search(f) for f in rail_bits)
                        if rail_bits
                        else bool(RAIL_UNUSED.search(clause))
                    )
                    if not used and says_unused:
                        continue
                    if not used:
                        problem = "but no power connection uses that rail"
                    elif says_unused:
                        problem = "but your power connections do use that rail"
                    elif PLURAL_SUPPLIES.search(clause):
                        problem = "but a rail takes exactly one supply"
                    else:
                        continue
                    self.ctx.error(
                        "power_wiring",
                        f"a note describes power on {pid}'s rail ({clause.strip()!r}), "
                        f"{problem}; drop power routing from the notes (the power wiring is "
                        "generated from your power_connections)",
                    )
                    return

    def check_note_settings(self) -> None:
        """Notes are free text from the model. Once a design has output settings, those
        are the only place a voltage to dial in may appear (the UI shows them), so a note
        telling the builder to set something to a voltage is rejected outright, whatever
        part or value it names, rather than trusting a match against the settings."""
        if not self.settings:
            return
        for note in self.ctx.design.notes:
            m = SET_TO_VOLTS.search(note)
            if m:
                self.ctx.error(
                    "output_setting",
                    f"a note gives a voltage to set ({m.group(0).strip()!r}); voltages to dial "
                    "in belong only in output_settings, so drop it from the notes",
                )

    @staticmethod
    def adjustable(part: Part, out: PowerOutput) -> bool:
        return bool(part.specs.attributes.get("adjustable")) and out.min_v < out.max_v

    def _check_headroom(self, source: Part, label: str, v_out: float) -> None:
        """A regulator needs its input above its output by the dropout voltage."""
        dropout = source.specs.attributes.get("dropout_v", 0)
        assert isinstance(dropout, (int, float))
        need = v_out + dropout
        for e in self.edges:
            if e.load.id != source.id or not self.own_input(source, e.input):
                continue
            upstream = self.settings.get(e.key) if self.adjustable(e.source, e.output) else None
            if upstream is not None:
                # Fed by another adjustable regulator: it runs at its own setting.
                nominal = low = upstream
                supply = f"{self.name(e.source, e.source_unit)} (set to {upstream:g}V)"
            else:
                low, high, nominal = self.edge_range(e)
                supply = f"{e.source.id} '{e.output.name}' ({fmt_v(low, high)})"
            if nominal < need:
                self.ctx.error(
                    "voltage",
                    f"{label} can't output {v_out:g}V from {supply}: it needs at least "
                    f"{need:g}V in ({dropout:g}V dropout)",
                )
            elif low < need:
                self.ctx.warn(
                    "voltage",
                    f"{label} drops below {v_out:g}V when {e.source.id} falls under {need:g}V "
                    "near the end of its charge",
                )

    # ---- voltage ranges ---------------------------------------------------------

    def out_range(
        self, part: Part, out: PowerOutput, unit: int, seen: frozenset[str] = frozenset()
    ) -> tuple[float, float, float]:
        """(lowest, highest, nominal) volts an output delivers. A pass-through output
        delivers what feeds its input; an adjustable one delivers its setting."""
        if self.adjustable(part, out):
            setting = self.settings.get((part.id, out.name, unit))
            if setting is not None:
                return (setting, setting, setting)
        if out.fed_by is not None and part.id not in seen:
            feeds = [e for e in self.edges if e.load.id == part.id and e.input.name == out.fed_by]
            if feeds:
                ranges = [
                    self.out_range(e.source, e.output, e.source_unit, seen | {part.id})
                    for e in feeds
                ]
                return (
                    min(r[0] for r in ranges),
                    max(r[1] for r in ranges),
                    min(r[2] for r in ranges),
                )
        return (out.min_v, out.max_v, out.nominal_v or (out.min_v + out.max_v) / 2)

    def edge_range(self, e: Edge) -> tuple[float, float, float]:
        return self.out_range(e.source, e.output, e.source_unit)

    # ---- voltage --------------------------------------------------------------

    def check_voltages(self) -> None:
        groups: dict[tuple[str, str, int], list[Edge]] = {}
        for e in self.edges:
            groups.setdefault(e.key, []).append(e)
        pending = {(e.source.id, e.output.name) for e in self.unassigned}
        for key in self.settings.keys() - groups.keys():
            pid, out_name, unit = key
            if (pid, out_name) in pending:
                continue  # its loads are there, waiting on a source_unit
            self.ctx.error(
                "output_setting",
                f"{self.name(self.ctx.parts[pid], unit)} '{out_name}' has an output setting but "
                "feeds nothing; remove the setting or connect its loads",
            )
        for key, edges in groups.items():
            source, out = edges[0].source, edges[0].output
            label = self.name(source, key[2])
            if self.adjustable(source, out):
                self._check_adjustable(key, edges, label)
                continue
            low, high, nominal = self.out_range(source, out, key[2])
            self.set_voltage[key] = nominal
            for e in edges:
                where = (
                    f"{source.id} '{out.name}' ({fmt_v(low, high)}) for "
                    f"{e.load.id} '{e.input.name}' ({fmt_v(e.input.min_v, e.input.max_v)})"
                )
                if high > e.input.max_v:
                    # Over-voltage damages parts: always an error.
                    self.ctx.error("voltage", f"voltage too high: {where}")
                elif nominal < e.input.min_v:
                    self.ctx.error("voltage", f"voltage too low: {where}")
                elif low < e.input.min_v:
                    # A battery sagging below the minimum near empty: the part cuts out early.
                    self.ctx.warn(
                        "voltage",
                        f"{e.load.id} may cut out when {source.id} drops below "
                        f"{e.input.min_v:g}V near the end of its charge",
                    )

    def record_input_voltages(self) -> None:
        """Keep the highest voltage fed to each input, across every unit and feed, so a
        board with several units is judged by its worst-fed one."""
        for e in self.edges:
            k = (e.load.id, e.input.name)
            high = self.edge_range(e)[1]
            self.ctx.input_max_v[k] = max(self.ctx.input_max_v.get(k, 0.0), high)

    def _check_adjustable(self, key: tuple[str, str, int], edges: list[Edge], label: str) -> None:
        source, out = edges[0].source, edges[0].output
        lo = max([out.min_v] + [e.input.min_v for e in edges])
        hi = min([out.max_v] + [e.input.max_v for e in edges])
        ranges = ", ".join(f"{e.load.id} {fmt_v(e.input.min_v, e.input.max_v)}" for e in edges)
        setting = self.settings.get(key)
        if setting is None:
            if lo > hi:
                self.ctx.error(
                    "voltage",
                    f"no single setting of adjustable {label} suits all its loads ({ranges})",
                )
            else:
                self.ctx.error(
                    "output_setting",
                    f"adjustable {label} '{out.name}' has no output setting; add one to "
                    f"output_settings (between {lo:g}V and {hi:g}V suits its loads: {ranges})",
                )
            # Keep checking current at the highest voltage it could be set to.
            self.set_voltage[key] = min(hi, out.max_v) if lo <= hi else out.max_v
            return
        self.set_voltage[key] = setting
        for e in edges:
            if not e.input.min_v <= setting <= e.input.max_v:
                problem = "too high" if setting > e.input.max_v else "too low"
                self.ctx.error(
                    "voltage",
                    f"voltage {problem}: {label} set to {setting:g}V for {e.load.id} "
                    f"'{e.input.name}' ({fmt_v(e.input.min_v, e.input.max_v)})",
                )
        self._check_headroom(source, label, setting)

    def supply_voltage(self, edge: Edge) -> float:
        """Worst-case voltage a load sees on this edge (lowest, so highest current)."""
        if edge.source.specs.attributes.get("adjustable") and edge.key in self.set_voltage:
            return self.set_voltage[edge.key]
        return self.edge_range(edge)[0]

    # ---- every part powered ---------------------------------------------------

    def check_coverage(self) -> None:
        ctx = self.ctx
        fed: dict[tuple[str, str], int] = {}
        for e in self.wiring:
            k = (e.load.id, e.input.name)
            fed[k] = fed.get(k, 0) + self.units(e)
        # Misnamed connections: by input when the input name was right (only the source
        # output was wrong), else as attempts on the part whose input is unknown.
        attempted: dict[tuple[str, str], int] = {}
        unknown_input: dict[str, int] = {}
        for load_id, inp, units in self.misnamed:
            if inp is not None:
                attempted[(load_id, inp.name)] = attempted.get((load_id, inp.name), 0) + units
            else:
                unknown_input[load_id] = unknown_input.get(load_id, 0) + units
        for pid, part in ctx.parts.items():
            inputs = part.specs.power_inputs
            if not inputs or is_driven(part):
                continue
            need = ctx.qty[pid]
            if part.specs.power_inputs_any_of or len(inputs) == 1:
                got = sum(fed.get((pid, i.name), 0) for i in inputs)
                tried = unknown_input.get(pid, 0) + sum(
                    attempted.get((pid, i.name), 0) for i in inputs
                )
                if got > need:
                    ctx.error(
                        "power_excess",
                        f"{got} power feeds for {need} {pid}: each unit must be fed exactly "
                        "once (one input, one supply), or its current gets counted twice",
                    )
                elif got + tried < need:
                    options = ", ".join(f"'{i.name}' {fmt_v(i.min_v, i.max_v)}" for i in inputs)
                    ctx.error(
                        "power_missing",
                        f"{need - got - tried} of {need} {pid} have no power connection "
                        f"(connect one of: {options})",
                    )
            else:
                # A misnamed input on a multi-input part could have meant any of them;
                # let each such attempt excuse one required input that comes up short.
                excuse = unknown_input.get(pid, 0)
                for i in inputs:
                    got = fed.get((pid, i.name), 0)
                    tried = attempted.get((pid, i.name), 0)
                    rail_units = {
                        e.source_unit
                        for e in self.wiring
                        if e.source.id == pid and e.output.fed_by == i.name
                    }
                    short_after_typos = got + tried + unknown_input.get(pid, 0) < need
                    if i.optional and rail_units and need > 1 and 0 < got < need:
                        if not short_after_typos:
                            continue
                        # Connections can't say which unit a feed reaches, so with several
                        # units and their pass-through outputs in use, feed every unit.
                        ctx.error(
                            "power_missing",
                            f"{pid} input '{i.name}' is fed for {got} of {need} units while "
                            f"their pass-through outputs are in use; feed it on every unit "
                            "(a connection can't say which unit it reaches)",
                        )
                        continue
                    if i.optional and got == 0:
                        # Fine unless something draws from an output it feeds.
                        used = [
                            e.output.name
                            for e in self.wiring
                            if e.source.id == pid and e.output.fed_by == i.name
                        ]
                        if used and not (tried or unknown_input.get(pid)):
                            ctx.error(
                                "power_missing",
                                f"{pid} '{used[0]}' carries power from its input '{i.name}' "
                                f"({fmt_v(i.min_v, i.max_v)}), which nothing feeds; power it "
                                "from one supply",
                            )
                        continue
                    if got > need:
                        ctx.error(
                            "power_excess",
                            f"{pid} input '{i.name}' has {got} power feeds for {need} units; "
                            "feed each unit's input exactly once",
                        )
                    elif got < need and not i.optional:
                        if got + tried >= need:
                            continue
                        if excuse >= need - got:
                            excuse -= need - got
                            continue
                        ctx.error(
                            "power_missing",
                            f"{pid} input '{i.name}' ({fmt_v(i.min_v, i.max_v)}) is not powered "
                            f"for {need - got} of {need} units; every input on this part "
                            "is required",
                        )

    # ---- current --------------------------------------------------------------

    def own_input(self, part: Part, inp: PowerInput) -> bool:
        """Does this input carry the part's own draw? (On multi-rail parts: the logic rail.)"""
        inputs = part.specs.power_inputs
        if part.specs.power_inputs_any_of or len(inputs) == 1:
            return True
        return inp.name == min(inputs, key=lambda i: i.max_v).name

    def motor_input(self, part: Part, inp: PowerInput) -> bool:
        """Does this input carry motor current? (On multi-rail drivers: the high-voltage rail.)"""
        inputs = part.specs.power_inputs
        if len(inputs) == 1:
            return True
        return inp.name == max(inputs, key=lambda i: i.max_v).name

    def motor_draw(self, driver: Part) -> Draw:
        total = Draw()
        for s in self.ctx.design.signal_connections:
            if s.provider != driver.id or s.interface not in DRIVEN_INTERFACES:
                continue
            motor = self.ctx.parts.get(s.consumer)
            if motor is None:
                continue
            n = s.quantity or self.ctx.qty[motor.id]
            typ = motor.specs.current_typical_ma or 0
            total.add(Draw(typ, motor.specs.current_peak_ma or typ), n)
        return total

    def unit_draw(
        self, part: Part, inp: PowerInput, v_in: float, unit: int, path: frozenset[str]
    ) -> Draw:
        """Current unit `unit` of `part` pulls through input `inp` when fed `v_in` volts."""
        s = part.specs
        qty = self.ctx.qty[part.id]
        draw = Draw()
        own = self.own_input(part, inp)
        if own:
            typ = s.current_typical_ma or 0
            draw.add(Draw(typ, s.current_peak_ma or typ))
        for out in s.power_outputs:
            if out.fed_by is not None:
                # A pass-through output's load comes through the input that feeds it.
                if out.fed_by == inp.name:
                    draw.add(self.output_load(part, out, unit, path))
                continue
            if not own:
                continue
            downstream = self.output_load(part, out, unit, path)
            v_out = self.set_voltage.get((part.id, out.name, unit), out.max_v)
            topology = str(s.attributes.get("topology", ""))
            if topology in SWITCHING:
                eff = float(s.attributes.get("efficiency_pct", DEFAULT_EFFICIENCY * 100)) / 100
                factor = v_out / (v_in * eff)
            else:
                factor = 1.0  # linear regulators and board power pins: current in = out
            draw.add(downstream, factor)
        if self.motor_input(part, inp):
            # Motor channels aren't assigned to driver units, so split motor current evenly.
            draw.add(self.motor_draw(part), 1 / qty)
        return draw

    def edge_draw(self, e: Edge, path: frozenset[str]) -> Draw:
        """What one connection pulls from its source: `units(e)` of the load's units.

        Units of a load can differ (two regulators carrying different loads), and the
        connection doesn't say which ones it feeds, so take the heaviest ones.

        Known limitation: there's no load_unit, so if two differently loaded regulators
        are fed by *separate* upstream supplies, each supply is charged for the heavier
        regulator. That over-counts (safe direction) rather than missing an overload.
        """
        v = self.supply_voltage(e)
        if not e.load.specs.power_outputs:
            # Leaf loads (servos, sensors) are identical per unit: no need to walk each one.
            total = Draw()
            total.add(self.unit_draw(e.load, e.input, v, 1, path), self.units(e))
            return total
        per_unit = [
            self.unit_draw(e.load, e.input, v, u, path)
            for u in range(1, self.ctx.qty[e.load.id] + 1)
        ]
        per_unit.sort(key=lambda d: d.peak, reverse=True)
        total = Draw()
        for d in per_unit[: self.units(e)]:
            total.add(d)
        return total

    def output_load(self, source: Part, out: PowerOutput, unit: int, path: frozenset[str]) -> Draw:
        key = (source.id, out.name, unit)
        if key in self._output_load:
            return self._output_load[key]
        if source.id in path:
            self.ctx.error("power_wiring", f"power loop through {source.id}: a part feeds itself")
            return Draw()
        total = Draw()
        for e in self.edges:
            if e.key == key:
                total.add(self.edge_draw(e, path | {source.id}))
        self._output_load[key] = total
        return total

    def check_current(self) -> None:
        outputs = {e.key: (e.source, e.output) for e in self.edges}
        # (part id, output name) of estimated outputs that got a specific near-limit
        # warning, so the generic "this is an estimate" note isn't repeated for them.
        near: set[tuple[str, str]] = set()
        for key, (source, out) in outputs.items():
            unit = key[2]
            load = self.output_load(source, out, unit, frozenset())
            capacity = out.max_current_ma
            if load.peak <= capacity:
                if out.current_estimated and load.peak > ESTIMATE_MARGIN * capacity:
                    near.add((source.id, out.name))
                    self.ctx.warn(
                        "power_current",
                        f"{self.name(source, unit)} '{out.name}' peaks at {fmt_ma(load.peak)}, "
                        f"{load.peak / capacity:.0%} of an estimated {fmt_ma(capacity)} limit "
                        "that isn't a manufacturer rating; there's little margin, so consider "
                        "splitting the load across more units or supplies",
                    )
                continue
            contributors = []
            for e in self.edges:
                if e.key == key:
                    d = self.edge_draw(e, frozenset({source.id}))
                    contributors.append((d.peak, f"{self.units(e)}x {e.load.id}"))
            contributors.sort(reverse=True)
            top = ", ".join(f"{name} {fmt_ma(ma)}" for ma, name in contributors[:3])
            self.ctx.error(
                "power_current",
                f"{self.name(source, unit)} '{out.name}' can supply {fmt_ma(capacity)} but its "
                f"loads can draw "
                f"{fmt_ma(load.peak)} at peak ({fmt_ma(load.typical)} typical); biggest: {top}. "
                "Use a higher-current source, or add more units and split the loads between "
                "them with source_unit.",
            )
        estimated = {(s.id, o.name): o for s, o in outputs.values() if o.current_estimated}
        for (pid, name), out in sorted(estimated.items()):
            if (pid, name) not in near:
                self.ctx.warn(
                    "power_current",
                    f"{pid} '{name}' is checked against an estimated "
                    f"{fmt_ma(out.max_current_ma)} limit, not a manufacturer rating; keep the "
                    "load well under it",
                )

    def check_battery_runtime(self) -> None:
        for pid, part in self.ctx.parts.items():
            if part.category != Category.BATTERY:
                continue
            for out in part.specs.power_outputs:
                if not out.capacity_mah:
                    continue
                load = Draw()
                for unit in range(1, self.ctx.qty[pid] + 1):
                    load.add(self.output_load(part, out, unit, frozenset()))
                if load.typical <= 0:
                    continue
                capacity = out.capacity_mah * self.ctx.qty[pid] * USABLE_BATTERY_FRACTION
                minutes = capacity / load.typical * 60
                if minutes < MIN_RUNTIME_MINUTES:
                    self.ctx.warn(
                        "battery_runtime",
                        f"{pid} lasts only about {minutes:.0f} minutes at typical draw "
                        f"({fmt_ma(load.typical)})",
                    )

    # ---- motor drivers --------------------------------------------------------

    def check_drivers(self) -> None:
        ctx = self.ctx
        for s in ctx.design.signal_connections:
            if s.interface not in DRIVEN_INTERFACES:
                continue
            driver, motor = ctx.parts.get(s.provider), ctx.parts.get(s.consumer)
            if driver is None or motor is None:
                continue
            # Voltage first: it doesn't depend on the driver listing a current rating.
            self._check_motor_voltage(driver, motor)
            attrs = driver.specs.attributes
            rated = attrs.get("max_current_per_channel_ma") or attrs.get("max_current_per_phase_ma")
            if not isinstance(rated, (int, float)):
                continue
            burst = attrs.get("peak_current_per_channel_ma", rated)
            assert isinstance(burst, (int, float))
            typ = motor.specs.current_typical_ma or 0
            peak = motor.specs.current_peak_ma or typ
            if typ > rated or peak > burst:
                ctx.error(
                    "driver_current",
                    f"{motor.id} draws {fmt_ma(typ)} running / {fmt_ma(peak)} stalled, more than "
                    f"{driver.id} handles per channel ({fmt_ma(rated)}, {fmt_ma(burst)} peak)",
                )
            elif peak > rated:
                ctx.warn(
                    "driver_current",
                    f"{motor.id} stall current {fmt_ma(peak)} exceeds {driver.id}'s continuous "
                    f"rating {fmt_ma(rated)}; avoid stalling it",
                )
            no_sink = attrs.get("max_current_no_heatsink_ma")
            if isinstance(no_sink, (int, float)) and typ > no_sink:
                ctx.warn(
                    "driver_current",
                    f"{driver.id} needs a heatsink or fan to drive {motor.id} at {fmt_ma(typ)}",
                )

    def _check_motor_voltage(self, driver: Part, motor: Part) -> None:
        if not motor.specs.power_inputs:
            return
        rating = motor.specs.power_inputs[0]
        drop = driver.specs.attributes.get("voltage_drop_v", 0)
        assert isinstance(drop, (int, float))
        for e in self.edges:
            if e.load.id != driver.id or not self.motor_input(driver, e.input):
                continue
            low, high, _ = self.edge_range(e)
            lo, hi = low - drop, high - drop
            if hi > rating.max_v:
                # Over-voltage damages parts, motors included: an error, like any other input.
                self.ctx.error(
                    "motor_voltage",
                    f"voltage too high: {motor.id} is rated {fmt_v(rating.min_v, rating.max_v)} "
                    f"but gets up to {hi:g}V through {driver.id} from {e.source.id}; power the "
                    "driver's motor supply from a lower-voltage source or a regulator",
                )
            elif lo < rating.min_v:
                self.ctx.warn(
                    "motor_voltage",
                    f"{motor.id} may stall: it gets as little as {lo:g}V through {driver.id} "
                    f"(rated {fmt_v(rating.min_v, rating.max_v)})",
                )


def check_power(ctx: Context) -> None:
    checker = PowerChecker(ctx)
    checker.resolve_edges()
    checker.resolve_settings()
    checker.check_note_settings()
    checker.check_note_pooling()
    checker.check_note_rails()
    checker.check_voltages()
    checker.record_input_voltages()
    checker.check_coverage()
    checker.check_current()
    checker.check_battery_runtime()
    checker.check_drivers()


def power_steps(design: Design, catalog: Catalog) -> list[PowerStep]:
    """Power wiring instructions for an accepted design, one step per supply unit,
    built from its verified connections and the same voltage and current numbers the
    checks used."""
    ctx = Context.build(design, catalog)
    checker = PowerChecker(ctx)
    checker.resolve_edges()
    checker.resolve_settings()
    checker.check_voltages()
    groups: dict[tuple[str, str, int], list[Edge]] = {}
    for e in checker.edges:
        groups.setdefault(e.key, []).append(e)
    steps = []
    for key, edges in groups.items():
        source, out, unit = edges[0].source, edges[0].output, key[2]
        if checker.adjustable(source, out):
            voltage = f"{checker.set_voltage[key]:g}V (set)"
        else:
            low, high, _ = checker.out_range(source, out, unit)
            voltage = fmt_v(low, high)
        load = checker.output_load(source, out, unit, frozenset())
        steps.append(
            PowerStep(
                source=source.id,
                source_output=out.name,
                source_unit=unit if ctx.qty[source.id] > 1 else None,
                voltage=voltage,
                loads=[
                    PowerLoad(part_id=e.load.id, input=e.input.name, quantity=checker.units(e))
                    for e in edges
                ],
                peak_ma=round(load.peak),
                max_ma=out.max_current_ma,
                max_estimated=out.current_estimated,
            )
        )
    return steps
