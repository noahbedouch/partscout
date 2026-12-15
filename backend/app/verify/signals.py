"""Signal checks: every required interface connected, capacity, pins, logic levels, I2C addresses.

The agent declares which part provides each interface to which (e.g. the PCA9685
provides pwm to 12 servos). Point-to-point interfaces (gpio, pwm, adc, uart, motor
channels) are counted against capacity; shared buses (i2c, spi) aren't, but devices
on one I2C bus with the same address are flagged.
"""

from app.models import Category, InterfaceType, LogicLevel, SignalConnection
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


def _units(ctx: Context, c: SignalConnection) -> int:
    return c.quantity or ctx.qty[c.consumer]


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
    served: dict[tuple[str, InterfaceType], int] = {}
    for c in valid:
        k = (c.consumer, c.interface)
        served[k] = served.get(k, 0) + _units(ctx, c)
    for pid, part in ctx.parts.items():
        for req in part.specs.interfaces_required:
            if req.type == InterfaceType.USB:
                continue
            need = ctx.qty[pid]
            got = served.get((pid, req.type), 0)
            if got < need:
                ctx.error(
                    "interface_missing",
                    f"{need - got} of {need} {pid} have no {req.type.value} connection "
                    f"(each needs {req.count}); connect them to a part that provides "
                    f"{req.type.value}",
                )


def _check_capacity(ctx: Context, valid: list[SignalConnection]) -> None:
    demand: dict[tuple[str, InterfaceType], int] = {}
    users: dict[tuple[str, InterfaceType], list[str]] = {}
    for c in valid:
        if c.interface in SHARED_BUSES:
            continue
        k = (c.provider, c.interface)
        n = _units(ctx, c) * required(ctx.parts[c.consumer], c.interface)
        demand[k] = demand.get(k, 0) + n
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
    used: dict[str, int] = {}
    for c in valid:
        if c.interface in PIN_INTERFACES and ctx.parts[c.provider].category in CONTROLLERS:
            n = _units(ctx, c) * required(ctx.parts[c.consumer], c.interface)
            used[c.provider] = used.get(c.provider, 0) + n
    for pid, n in used.items():
        pins = provided(ctx.parts[pid], InterfaceType.GPIO) * ctx.qty[pid]
        if n > pins:
            ctx.error(
                "pin_count",
                f"{pid} has {pins} I/O pins but the design uses {n} for gpio, pwm, and adc "
                "combined",
            )


def _check_logic_levels(ctx: Context, valid: list[SignalConnection]) -> None:
    mismatched: list[tuple[SignalConnection, int]] = []
    for c in valid:
        if c.interface in NO_LOGIC_CHECK:
            continue
        levels = {ctx.parts[c.provider].specs.logic_level, ctx.parts[c.consumer].specs.logic_level}
        if levels == {LogicLevel.V3_3, LogicLevel.V5}:
            lines = _units(ctx, c) * required(ctx.parts[c.consumer], c.interface)
            mismatched.append((c, lines))
    if not mismatched:
        return

    def describe(c: SignalConnection) -> str:
        p, q = ctx.parts[c.provider], ctx.parts[c.consumer]
        return (
            f"{p.id} ({p.specs.logic_level.value}) -> {q.id} ({q.specs.logic_level.value}) "
            f"{c.interface.value}"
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
            f"3.3V and 5V logic are connected directly: {links}. Add a level shifter or use "
            "parts with compatible logic",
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
    by_bus: dict[str, dict[str, list[str]]] = {}
    for c in valid:
        if c.interface != InterfaceType.I2C:
            continue
        address = ctx.parts[c.consumer].specs.attributes.get("i2c_address_default")
        if not isinstance(address, str):
            continue
        devices = by_bus.setdefault(c.provider, {}).setdefault(address, [])
        devices.extend([c.consumer] * _units(ctx, c))
    for bus, addresses in by_bus.items():
        for address, devices in addresses.items():
            if len(devices) > 1:
                ctx.warn(
                    "i2c_address",
                    f"{len(devices)} devices share I2C address {address} on {bus} "
                    f"({', '.join(sorted(set(devices)))}); change addresses (jumpers or XSHUT "
                    "pins) or use a second bus",
                )
