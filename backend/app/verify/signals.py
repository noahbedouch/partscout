"""Signal checks: every required interface connected, capacity, pins, logic levels, I2C addresses.

The agent declares which part provides each interface to which (e.g. the PCA9685
provides pwm to 12 servos). Point-to-point interfaces (gpio, pwm, adc, uart, motor
channels) are counted against capacity; shared buses (i2c, spi) aren't, but devices
on one I2C bus with the same address are flagged.
"""

from collections import Counter

from app.models import Category, InterfaceType, LogicLevel, Part, SignalConnection
from app.verify.context import Context, provided, required

SHARED_BUSES = {InterfaceType.I2C, InterfaceType.SPI, InterfaceType.USB}
PIN_INTERFACES = {InterfaceType.GPIO, InterfaceType.PWM, InterfaceType.ADC}
NO_LOGIC_CHECK = {
    InterfaceType.DC_MOTOR,
    InterfaceType.STEPPER,
    InterfaceType.LEVEL_SHIFT,
    InterfaceType.USB,
}
CONTROLLERS = {Category.MICROCONTROLLER, Category.SBC}
MAX_3V3_LOGIC_V = 3.6  # a logic supply above this puts the signal lines at 5V
I2C_LINES = 2  # SDA and SCL: one shifted pair serves a whole bus


def _units(ctx: Context, c: SignalConnection) -> int:
    return ctx.units(c.consumer, c.quantity)


def _lines(ctx: Context, c: SignalConnection) -> int:
    """Interface lines (pins, channels) a connection takes: the count each consumer
    unit requires, times the units it serves."""
    return _units(ctx, c) * required(ctx.parts[c.consumer], c.interface)


def check_signals(ctx: Context) -> None:
    valid: list[SignalConnection] = []
    for c in ctx.design.signal_connections:
        provider, consumer = ctx.parts.get(c.provider), ctx.parts.get(c.consumer)
        if provider is None or consumer is None:
            missing = c.provider if provider is None else c.consumer
            ctx.error("signal_wiring", f"signal connection uses {missing!r}, not on the BOM")
            continue
        if provided(provider, c.interface) == 0:
            ctx.error("signal_wiring", f"{provider.id} doesn't provide {c.interface.value}")
            continue
        if c.quantity is not None and c.quantity > ctx.qty[consumer.id]:
            ctx.error(
                "signal_wiring",
                f"{c.provider} -> {c.consumer} {c.interface.value} has quantity {c.quantity} "
                f"but the BOM has only {ctx.qty[consumer.id]} {consumer.id}; quantity counts "
                f"units of {consumer.id}, not pins (each unit already gets the "
                f"{required(consumer, c.interface)} it requires)",
            )
            # Check the rest as if it served every unit, so one mistake isn't reported
            # again as missing or over-allocated connections.
            c = c.model_copy(update={"quantity": ctx.qty[consumer.id]})
        if required(consumer, c.interface) == 0:
            ctx.warn(
                "signal_wiring",
                f"{consumer.id} doesn't need {c.interface.value}; ignored that connection",
            )
            continue
        valid.append(c)

    _check_coverage(ctx, valid)
    _check_capacity(ctx, valid)
    _check_controller_pins(ctx, valid)
    _check_logic_levels(ctx, valid)
    _check_i2c_addresses(ctx, valid)


def _check_coverage(ctx: Context, valid: list[SignalConnection]) -> None:
    served: Counter[tuple[str, InterfaceType]] = Counter()
    for c in valid:
        served[(c.consumer, c.interface)] += _units(ctx, c)
    for pid, part in ctx.parts.items():
        for req in part.specs.interfaces_required:
            if req.type == InterfaceType.USB:
                continue
            need = ctx.qty[pid]
            got = served[(pid, req.type)]
            if got > need:
                ctx.error(
                    "interface_capacity",
                    f"signal connections give {req.type.value} to {got} {pid} but the BOM has "
                    f"{need}; give each unit exactly one connection",
                )
            if got < need:
                ctx.error(
                    "interface_missing",
                    f"{need - got} of {need} {pid} have no {req.type.value} connection "
                    f"(each needs {req.count}); connect them to a part that provides "
                    f"{req.type.value}",
                )


def _check_capacity(ctx: Context, valid: list[SignalConnection]) -> None:
    demand: Counter[tuple[str, InterfaceType]] = Counter()
    users: dict[tuple[str, InterfaceType], list[str]] = {}
    for c in valid:
        if c.interface in SHARED_BUSES:
            continue
        k = (c.provider, c.interface)
        demand[k] += _lines(ctx, c)
        users.setdefault(k, []).append(f"{_units(ctx, c)}x {c.consumer}")
    for (pid, kind), need in demand.items():
        have = provided(ctx.parts[pid], kind) * ctx.qty[pid]
        if need > have:
            ctx.error(
                "interface_capacity",
                f"{pid} provides {have} {kind.value} but {need} are needed by "
                f"{', '.join(users[(pid, kind)])}; add another provider (e.g. a driver board) "
                "or spread the load",
            )


def _check_controller_pins(ctx: Context, valid: list[SignalConnection]) -> None:
    """On boards, gpio, pwm and adc share the same physical pins."""
    used: Counter[str] = Counter()
    for c in valid:
        if c.interface in PIN_INTERFACES and ctx.parts[c.provider].category in CONTROLLERS:
            used[c.provider] += _lines(ctx, c)
    for pid, n in used.items():
        pins = provided(ctx.parts[pid], InterfaceType.GPIO) * ctx.qty[pid]
        if n > pins:
            ctx.error(
                "pin_count",
                f"{pid} has {pins} I/O pins but the design uses {n} for gpio, pwm, and adc "
                "combined",
            )


def _supply_v(ctx: Context, part: Part) -> float | None:
    """Volts on the input a part's signal lines are pulled up to, if it has one and
    it's fed."""
    if part.specs.logic_supply is None:
        return None
    return ctx.input_max_v.get((part.id, part.specs.logic_supply))


def _level(ctx: Context, part: Part) -> LogicLevel:
    """A part's logic level as wired: a part whose signals follow its logic supply
    runs at 5V when that supply is above 3.3V logic range."""
    volts = _supply_v(ctx, part)
    if volts is not None and volts > MAX_3V3_LOGIC_V:
        return LogicLevel.V5
    return part.specs.logic_level


def _check_logic_levels(ctx: Context, valid: list[SignalConnection]) -> None:
    mismatched: list[tuple[SignalConnection, int]] = []
    shifted_buses: set[str] = set()
    for c in valid:
        if c.interface in NO_LOGIC_CHECK:
            continue
        levels = {_level(ctx, ctx.parts[c.provider]), _level(ctx, ctx.parts[c.consumer])}
        if levels == {LogicLevel.V3_3, LogicLevel.V5}:
            if c.interface == InterfaceType.I2C:
                lines = 0 if c.provider in shifted_buses else I2C_LINES
                shifted_buses.add(c.provider)
            else:
                lines = _lines(ctx, c)
            mismatched.append((c, lines))
    if not mismatched:
        return

    def label(part: Part) -> str:
        level = _level(ctx, part)
        volts = _supply_v(ctx, part)
        if level != part.specs.logic_level and volts is not None:
            return f"{part.id} ({level.value}: its '{part.specs.logic_supply}' is fed {volts:g}V)"
        return f"{part.id} ({level.value})"

    def describe(c: SignalConnection) -> str:
        p, q = ctx.parts[c.provider], ctx.parts[c.consumer]
        return f"{label(p)} -> {label(q)} {c.interface.value}"

    # Parts that would be compatible if their logic supply came from 3.3V instead.
    resuppliable = sorted(
        {
            f"{part.id}'s '{part.specs.logic_supply}'"
            for c, _ in mismatched
            for part in (ctx.parts[c.provider], ctx.parts[c.consumer])
            if _level(ctx, part) != part.specs.logic_level
        }
    )
    fix = "Add a level shifter or use parts with compatible logic"
    if resuppliable:
        fix = (
            f"Power {' and '.join(resuppliable)} from 3.3V (e.g. the controller's 3.3V pin or "
            "a 3.3V regulator), add a level shifter, or use parts with compatible logic"
        )

    channels = sum(
        provided(p, InterfaceType.LEVEL_SHIFT) * ctx.qty[pid]
        for pid, p in ctx.parts.items()
        if p.category == Category.LEVEL_SHIFTER
    )
    needed = sum(lines for _, lines in mismatched)
    links = "; ".join(describe(c) for c, _ in mismatched)
    if channels == 0:
        ctx.error(
            "logic_level",
            f"3.3V and 5V logic are connected directly: {links}. {fix}",
        )
    elif channels < needed:
        ctx.error(
            "logic_level",
            f"{needed} signal lines need level shifting but the level shifters provide only "
            f"{channels} channels: {links}",
        )
    else:
        ctx.warn("logic_level", f"route these signals through the level shifter: {links}")


def _check_i2c_addresses(ctx: Context, valid: list[SignalConnection]) -> None:
    # bus (the provider) -> address -> consumer part id -> units at that address
    by_bus: dict[str, dict[str, Counter[str]]] = {}
    for c in valid:
        if c.interface != InterfaceType.I2C:
            continue
        address = ctx.parts[c.consumer].specs.attributes.get("i2c_address_default")
        if not isinstance(address, str):
            continue
        devices = by_bus.setdefault(c.provider, {}).setdefault(address, Counter())
        devices[c.consumer] += _units(ctx, c)
    for bus, addresses in by_bus.items():
        for address, devices in addresses.items():
            count = devices.total()
            if count > 1:
                ctx.warn(
                    "i2c_address",
                    f"{count} devices share I2C address {address} on {bus} "
                    f"({', '.join(sorted(devices))}); change addresses (jumpers or XSHUT "
                    "pins) or use a second bus",
                )
