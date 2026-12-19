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

from collections import Counter
from dataclasses import dataclass

from app.models import (
    Category,
    Part,
    PartSpecs,
    PowerConnection,
    PowerInput,
    PowerLoad,
    PowerOutput,
    PowerStep,
    SignalConnection,
)
from app.verify.context import (
    DRIVEN_INTERFACES,
    Context,
    find_input,
    find_output,
    fmt_ma,
    fmt_v,
    is_driven,
    provided,
    required,
)
from app.verify.notes import check_note_pooling, check_note_settings

SWITCHING = {"buck", "boost", "buck-boost"}
DEFAULT_EFFICIENCY = 0.85
MIN_RUNTIME_MINUTES = 15
USABLE_BATTERY_FRACTION = 0.8
# Share of an estimated (unrated) current limit a peak can reach before it's flagged as
# too close. Peaks already assume every motor and servo stalls at once, so this warns
# rather than rejects.
ESTIMATE_MARGIN = 0.8

# One unit's power output: (source id, output name, unit).
OutputKey = tuple[str, str, int]


@dataclass
class Edge:
    conn: PowerConnection
    source: Part
    output: PowerOutput
    load: Part
    input: PowerInput
    source_unit: int  # which unit of the source (1-based) feeds this connection

    @property
    def key(self) -> OutputKey:
        return (self.source.id, self.output.name, self.source_unit)


@dataclass
class Draw:
    typical: float = 0.0
    peak: float = 0.0

    @classmethod
    def of(cls, specs: PartSpecs) -> "Draw":
        """A part's own draw. With no peak listed, its typical draw is its peak."""
        typical = specs.current_typical_ma or 0
        return cls(typical, specs.current_peak_ma or typical)

    def add(self, other: "Draw", scale: float = 1.0) -> None:
        self.typical += other.typical * scale
        self.peak += other.peak * scale

    def scaled(self, n: float) -> "Draw":
        return Draw(self.typical * n, self.peak * n)


def adjustable(part: Part, out: PowerOutput) -> bool:
    return bool(part.specs.attributes.get("adjustable")) and out.min_v < out.max_v


def own_input(part: Part, inp: PowerInput) -> bool:
    """Does this input carry the part's own draw? (On multi-rail parts: the logic rail.)"""
    inputs = part.specs.power_inputs
    if part.specs.power_inputs_any_of or len(inputs) == 1:
        return True
    return inp.name == min(inputs, key=lambda i: i.max_v).name


def motor_input(part: Part, inp: PowerInput) -> bool:
    """Does this input carry motor current? (On multi-rail drivers: the high-voltage rail.)"""
    inputs = part.specs.power_inputs
    if len(inputs) == 1:
        return True
    return inp.name == max(inputs, key=lambda i: i.max_v).name


def number_attr(part: Part, key: str, default: float) -> float:
    """An attribute that must be a number (attributes are untyped in the catalog)."""
    value = part.specs.attributes.get(key, default)
    assert isinstance(value, (int, float))
    return value


class PowerChecker:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.edges: list[Edge] = []
        # The same edges grouped by the output feeding them, in connection order.
        self.by_output: dict[OutputKey, list[Edge]] = {}
        # Connections from a multi-unit source with no source_unit. They get one error
        # asking for the unit and stay out of voltage and current checks, but still count
        # as wiring, so the same mistake isn't reported again as unpowered parts or an
        # unused rail.
        self.unassigned: list[Edge] = []
        # Connections already rejected for naming an output or input the part doesn't
        # have: (load id, load input if it exists, units). Coverage counts them as
        # attempted feeds, so a typo isn't reported again as an unpowered part.
        self.misnamed: list[tuple[str, PowerInput | None, int]] = []
        # Volts the design sets each adjustable output to.
        self.settings: dict[OutputKey, float] = {}
        # Volts each output in use runs at, as the current checks see it (for an
        # adjustable output: its setting, or the highest it could be set to).
        self.output_v: dict[OutputKey, float] = {}
        self._output_load: dict[OutputKey, Draw] = {}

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
                self.misnamed.append((load.id, inp, ctx.units(load.id, c.quantity)))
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
            count = ctx.qty[source.id]
            if c.source_unit is None and count > 1:
                # Reported once per source, after the loop.
                self.unassigned.append(Edge(c, source, output, load, inp, 0))
                no_unit.setdefault(source.id, []).append((row, c))
            elif c.source_unit is not None and c.source_unit > count:
                ctx.error(
                    "power_wiring",
                    f"source_unit {c.source_unit} for {source.id}, but the BOM has only {count}",
                )
            else:
                self.edges.append(Edge(c, source, output, load, inp, c.source_unit or 1))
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
        for e in self.edges:
            self.by_output.setdefault(e.key, []).append(e)

    @property
    def wiring(self) -> list[Edge]:
        """Every connection that names real parts, including ones still missing a unit."""
        return self.edges + self.unassigned

    def name(self, source: Part, unit: int) -> str:
        return f"{source.id} #{unit}" if self.ctx.qty[source.id] > 1 else source.id

    def units(self, edge: Edge) -> int:
        return self.ctx.units(edge.load.id, edge.conn.quantity)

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
            if not adjustable(part, out):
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

    def _check_settings_in_use(self) -> None:
        pending = {(e.source.id, e.output.name) for e in self.unassigned}
        # Sorted, not in the order the design lists its settings: the agent stops a run
        # whose rejection repeats the last one word for word, so the same mistakes must
        # read the same however the model orders them.
        for key in sorted(self.settings):
            pid, out_name, unit = key
            if key in self.by_output or (pid, out_name) in pending:
                continue  # in use, or its loads are there waiting on a source_unit
            self.ctx.error(
                "output_setting",
                f"{self.name(self.ctx.parts[pid], unit)} '{out_name}' has an output setting but "
                "feeds nothing; remove the setting or connect its loads",
            )

    def _check_headroom(self, source: Part, label: str, v_out: float) -> None:
        """A regulator needs its input above its output by the dropout voltage."""
        dropout = number_attr(source, "dropout_v", 0)
        need = v_out + dropout
        for e in self.edges:
            if e.load.id != source.id or not own_input(source, e.input):
                continue
            # Fed by another adjustable regulator, the range is that one's setting.
            low, high, nominal = self.edge_range(e)
            setting = self.settings.get(e.key) if adjustable(e.source, e.output) else None
            if setting is not None:
                supply = f"{self.name(e.source, e.source_unit)} (set to {setting:g}V)"
            else:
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
        if adjustable(part, out):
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
        self._check_settings_in_use()
        for key, edges in self.by_output.items():
            source, out = edges[0].source, edges[0].output
            label = self.name(source, key[2])
            if adjustable(source, out):
                self._check_adjustable(key, edges, label)
                continue
            low, high, nominal = self.out_range(source, out, key[2])
            self.output_v[key] = nominal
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

    def _check_adjustable(self, key: OutputKey, edges: list[Edge], label: str) -> None:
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
            self.output_v[key] = hi if lo <= hi else out.max_v
            return
        self.output_v[key] = setting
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
        if edge.source.specs.attributes.get("adjustable") and edge.key in self.output_v:
            return self.output_v[edge.key]
        return self.edge_range(edge)[0]

    # ---- every part powered ---------------------------------------------------

    def check_coverage(self) -> None:
        wiring = self.wiring
        fed: Counter[tuple[str, str]] = Counter()  # (load id, input name) -> units fed
        for e in wiring:
            fed[(e.load.id, e.input.name)] += self.units(e)
        # Misnamed connections: by input when the input name was right (only the source
        # output was wrong), else as attempts on the part whose input is unknown.
        attempted: Counter[tuple[str, str]] = Counter()
        unknown_input: Counter[str] = Counter()
        for load_id, inp, units in self.misnamed:
            if inp is not None:
                attempted[(load_id, inp.name)] += units
            else:
                unknown_input[load_id] += units
        for part in self.ctx.parts.values():
            inputs = part.specs.power_inputs
            if not inputs or is_driven(part):
                continue
            if part.specs.power_inputs_any_of or len(inputs) == 1:
                self._check_fed_once(part, fed, attempted, unknown_input[part.id])
            else:
                self._check_every_rail_fed(part, wiring, fed, attempted, unknown_input[part.id])

    def _check_fed_once(
        self,
        part: Part,
        fed: Counter[tuple[str, str]],
        attempted: Counter[tuple[str, str]],
        unknown_input: int,
    ) -> None:
        """A part with one input, or alternatives (USB or VIN): each unit fed exactly once."""
        pid, inputs, need = part.id, part.specs.power_inputs, self.ctx.qty[part.id]
        got = sum(fed[(pid, i.name)] for i in inputs)
        tried = unknown_input + sum(attempted[(pid, i.name)] for i in inputs)
        if got > need:
            self.ctx.error(
                "power_excess",
                f"{got} power feeds for {need} {pid}: each unit must be fed exactly "
                "once (one input, one supply), or its current gets counted twice",
            )
        elif got + tried < need:
            options = ", ".join(f"'{i.name}' {fmt_v(i.min_v, i.max_v)}" for i in inputs)
            self.ctx.error(
                "power_missing",
                f"{need - got - tried} of {need} {pid} have no power connection "
                f"(connect one of: {options})",
            )

    def _check_every_rail_fed(
        self,
        part: Part,
        wiring: list[Edge],
        fed: Counter[tuple[str, str]],
        attempted: Counter[tuple[str, str]],
        unknown_input: int,
    ) -> None:
        """A part whose inputs are separate rails (logic + motor): every required one fed
        on every unit, and an optional one fed when its pass-through outputs are used."""
        pid, need = part.id, self.ctx.qty[part.id]
        # A misnamed input on a multi-input part could have meant any of them;
        # let each such attempt excuse one required input that comes up short.
        excuse = unknown_input
        for i in part.specs.power_inputs:
            got = fed[(pid, i.name)]
            tried = attempted[(pid, i.name)]
            # Connections drawing from the pass-through outputs this input feeds.
            rail = [e for e in wiring if e.source.id == pid and e.output.fed_by == i.name]
            if i.optional and rail and need > 1 and 0 < got < need:
                if got + tried + unknown_input >= need:
                    continue  # the misnamed connections may be the missing feeds
                # Connections can't say which unit a feed reaches, so with several
                # units and their pass-through outputs in use, feed every unit.
                self.ctx.error(
                    "power_missing",
                    f"{pid} input '{i.name}' is fed for {got} of {need} units while "
                    f"their pass-through outputs are in use; feed it on every unit "
                    "(a connection can't say which unit it reaches)",
                )
                continue
            if i.optional and got == 0:
                # Fine unless something draws from an output it feeds.
                if rail and not (tried or unknown_input):
                    self.ctx.error(
                        "power_missing",
                        f"{pid} '{rail[0].output.name}' carries power from its input "
                        f"'{i.name}' ({fmt_v(i.min_v, i.max_v)}), which nothing feeds; power "
                        "it from one supply",
                    )
                continue
            if got > need:
                self.ctx.error(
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
                self.ctx.error(
                    "power_missing",
                    f"{pid} input '{i.name}' ({fmt_v(i.min_v, i.max_v)}) is not powered "
                    f"for {need - got} of {need} units; every input on this part "
                    "is required",
                )

    # ---- current --------------------------------------------------------------

    def motor_draw(self, driver: Part) -> Draw:
        total = Draw()
        for s in self.ctx.design.signal_connections:
            if s.provider != driver.id or s.interface not in DRIVEN_INTERFACES:
                continue
            motor = self.ctx.parts.get(s.consumer)
            if motor is None:
                continue
            total.add(Draw.of(motor.specs), self.ctx.units(motor.id, s.quantity))
        return total

    def unit_draw(
        self, part: Part, inp: PowerInput, v_in: float, unit: int, path: frozenset[str]
    ) -> Draw:
        """Current unit `unit` of `part` pulls through input `inp` when fed `v_in` volts."""
        s = part.specs
        draw = Draw()
        own = own_input(part, inp)
        if own:
            draw.add(Draw.of(s))
        # A switching regulator converts power; linear regulators and board power pins
        # pass current straight through.
        switching = str(s.attributes.get("topology", "")) in SWITCHING
        for out in s.power_outputs:
            if out.fed_by is not None:
                # A pass-through output's load comes through the input that feeds it.
                if out.fed_by == inp.name:
                    draw.add(self.output_load(part, out, unit, path))
            elif own:
                downstream = self.output_load(part, out, unit, path)
                if switching:
                    # Read only when an output converts power: a part with an unparsable
                    # efficiency that feeds nothing must not fail the whole check.
                    pct = float(s.attributes.get("efficiency_pct", DEFAULT_EFFICIENCY * 100))
                    v_out = self.output_v.get((part.id, out.name, unit), out.max_v)
                    draw.add(downstream, v_out / (v_in * pct / 100))
                else:
                    draw.add(downstream)
        if motor_input(part, inp):
            # Motor channels aren't assigned to driver units, so split motor current evenly.
            draw.add(self.motor_draw(part), 1 / self.ctx.qty[part.id])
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
            return self.unit_draw(e.load, e.input, v, 1, path).scaled(self.units(e))
        per_unit = sorted(
            (
                self.unit_draw(e.load, e.input, v, u, path)
                for u in range(1, self.ctx.qty[e.load.id] + 1)
            ),
            key=lambda d: d.peak,
            reverse=True,
        )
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
        for e in self.by_output.get(key, []):
            total.add(self.edge_draw(e, path | {source.id}))
        self._output_load[key] = total
        return total

    def check_current(self) -> None:
        # (part id, output name) of estimated outputs that got a specific near-limit
        # warning, so the generic "this is an estimate" note isn't repeated for them.
        near: set[tuple[str, str]] = set()
        estimated: dict[tuple[str, str], PowerOutput] = {}
        for key, edges in self.by_output.items():
            source, out, unit = edges[0].source, edges[0].output, key[2]
            if out.current_estimated:
                estimated[(source.id, out.name)] = out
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
            contributors = sorted(
                (
                    (
                        self.edge_draw(e, frozenset({source.id})).peak,
                        f"{self.units(e)}x {e.load.id}",
                    )
                    for e in edges
                ),
                reverse=True,
            )
            top = ", ".join(f"{name} {fmt_ma(ma)}" for ma, name in contributors[:3])
            self.ctx.error(
                "power_current",
                f"{self.name(source, unit)} '{out.name}' can supply {fmt_ma(capacity)} but its "
                f"loads can draw "
                f"{fmt_ma(load.peak)} at peak ({fmt_ma(load.typical)} typical); biggest: {top}. "
                "Use a higher-current source, or add more units and split the loads between "
                "them with source_unit.",
            )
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
            burst = number_attr(driver, "peak_current_per_channel_ma", rated)
            draw = Draw.of(motor.specs)
            typ, peak = draw.typical, draw.peak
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
        drop = number_attr(driver, "voltage_drop_v", 0)
        for e in self.edges:
            if e.load.id != driver.id or not motor_input(driver, e.input):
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


def check_power(ctx: Context) -> PowerChecker:
    """Runs every power check, adding findings to ctx.issues. Returns the checker, whose
    resolved wiring the wiring steps are built from."""
    checker = PowerChecker(ctx)
    checker.resolve_edges()
    checker.resolve_settings()
    if checker.settings:
        check_note_settings(ctx)
    check_note_pooling(ctx)
    checker.check_voltages()
    checker.record_input_voltages()
    checker.check_coverage()
    checker.check_current()
    checker.check_battery_runtime()
    checker.check_drivers()
    return checker


def check_motor_links(ctx: Context, links: list[SignalConnection]) -> None:
    """For drafts only (the check_power tool; submit_design's signal checks cover this).
    Motor current and motor voltage are checked through driver -> motor links, so a
    motor without one would silently count as drawing nothing. Only a link from a part
    that provides the interface the motor needs counts: current is added through
    drivers only."""
    for part in ctx.parts.values():
        if not is_driven(part):
            continue
        linked = sum(
            ctx.units(part.id, s.quantity)
            for s in links
            if s.consumer == part.id
            and s.interface in DRIVEN_INTERFACES
            and s.provider in ctx.parts
            and provided(ctx.parts[s.provider], s.interface) > 0
            and required(part, s.interface) > 0
        )
        need = ctx.qty[part.id]
        if linked < need:
            ctx.error(
                "motor_link",
                f"{need - linked} of {need} {part.id} have no driver link, so their current "
                "and voltage aren't checked; add the driver -> motor signal_connection "
                "(dc_motor or stepper) from the driver that runs them",
            )


def supply_steps(checker: PowerChecker) -> list[PowerStep]:
    """One step per supply unit in the checker's resolved wiring: what it feeds and its
    peak load against its limit. Works on unfinished wiring too (the check_power tool):
    an adjustable output with no setting is labelled as such."""
    steps = []
    for key, edges in checker.by_output.items():
        source, out, unit = edges[0].source, edges[0].output, key[2]
        if adjustable(source, out):
            setting = checker.settings.get(key)
            voltage = f"{setting:g}V (set)" if setting is not None else "not set"
        else:
            low, high, _ = checker.out_range(source, out, unit)
            voltage = fmt_v(low, high)
        load = checker.output_load(source, out, unit, frozenset())
        steps.append(
            PowerStep(
                source=source.id,
                source_output=out.name,
                source_unit=unit if checker.ctx.qty[source.id] > 1 else None,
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
