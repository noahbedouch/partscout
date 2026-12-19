"""Pydantic models shared by the API, the catalog, the agent, and the verifier.

Units are fixed so the verifier never has to guess: volts (V), milliamps (mA), US dollars.
"""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, model_validator


class Category(StrEnum):
    MICROCONTROLLER = "microcontroller"
    SBC = "sbc"  # single-board computer, e.g. Raspberry Pi
    SERVO = "servo"
    SERVO_DRIVER = "servo_driver"
    REGULATOR = "regulator"
    BATTERY = "battery"
    POWER_SUPPLY = "power_supply"  # wall adapters
    SENSOR = "sensor"
    MOTOR = "motor"
    MOTOR_DRIVER = "motor_driver"
    LEVEL_SHIFTER = "level_shifter"
    CONNECTOR = "connector"
    STRUCTURAL = "structural"


class LogicLevel(StrEnum):
    V3_3 = "3.3V"
    V5 = "5V"
    TOLERANT = "3.3V/5V"  # works with either (e.g. breakouts with onboard level shifting)
    NA = "n/a"  # no logic signals (batteries, regulators, plain motors)


class InterfaceType(StrEnum):
    GPIO = "gpio"
    PWM = "pwm"
    ADC = "adc"
    I2C = "i2c"
    SPI = "spi"
    UART = "uart"
    USB = "usb"
    DC_MOTOR = "dc_motor"  # a motor driver's output channel for one DC motor
    STEPPER = "stepper"  # a driver's output for one stepper motor
    LEVEL_SHIFT = "level_shift"  # one bidirectional level-shifting channel


class Interface(BaseModel):
    type: InterfaceType
    count: int = Field(ge=1)


def _check_range(min_v: float, max_v: float) -> None:
    if min_v > max_v:
        raise ValueError(f"min_v {min_v} > max_v {max_v}")


class PowerInput(BaseModel):
    """One way of powering a part. Boards often have several (USB, barrel jack, VIN pin)."""

    name: str
    min_v: float = Field(gt=0)
    max_v: float = Field(gt=0)
    # Can be left unpowered, e.g. a servo driver's V+ rail when the servos are powered
    # directly. If an output fed by it is used, it must be powered.
    optional: bool = False

    @model_validator(mode="after")
    def _range_ok(self) -> "PowerInput":
        _check_range(self.min_v, self.max_v)
        return self


class PowerOutput(BaseModel):
    """Power a part can supply: a regulator's output, a battery, a board's 3.3V pin."""

    name: str
    min_v: float = Field(gt=0)
    max_v: float = Field(gt=0)
    nominal_v: float | None = None
    max_current_ma: float = Field(gt=0)
    capacity_mah: float | None = None  # batteries only
    # Pass-through outputs: the name of the input this output carries straight through
    # (a servo driver's V+ terminal -> its servo headers). Its voltage is whatever feeds
    # that input, and its load is drawn through that input. None = the part's own output.
    fed_by: str | None = None
    # max_current_ma is our estimate, not a manufacturer rating.
    current_estimated: bool = False

    @model_validator(mode="after")
    def _range_ok(self) -> "PowerOutput":
        _check_range(self.min_v, self.max_v)
        return self


class PartSpecs(BaseModel):
    power_inputs: list[PowerInput] = []
    # True when the inputs are alternatives (a board powered by USB *or* VIN). False
    # when every listed input is a separate rail that must be powered (logic + motor).
    power_inputs_any_of: bool = False
    logic_level: LogicLevel = LogicLevel.NA
    # The power input its signal lines are pulled up to (a PCA9685's I2C pull-ups go to
    # VCC). Fed above 3.6V its signals sit at 5V, so a 3.3V part on them needs a level
    # shifter; fed from 3.3V it keeps logic_level.
    logic_supply: str | None = None
    current_typical_ma: float | None = Field(default=None, ge=0)
    current_peak_ma: float | None = Field(default=None, ge=0)
    power_outputs: list[PowerOutput] = []
    interfaces_provided: list[Interface] = []
    interfaces_required: list[Interface] = []
    # Category-specific extras: torque_kg_cm, range_cm, stall_current_ma, ...
    attributes: dict[str, float | int | str | bool] = {}

    @model_validator(mode="after")
    def _inputs_named_exist(self) -> "PartSpecs":
        names = {i.name for i in self.power_inputs}
        for out in self.power_outputs:
            if out.fed_by is not None and out.fed_by not in names:
                raise ValueError(f"output {out.name!r} is fed_by unknown input {out.fed_by!r}")
        if self.logic_supply is not None and self.logic_supply not in names:
            raise ValueError(f"logic_supply names unknown input {self.logic_supply!r}")
        return self


class Part(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str
    manufacturer: str
    mpn: str  # manufacturer part number
    category: Category
    price_usd: float = Field(gt=0)
    url: HttpUrl
    description: str
    specs: PartSpecs


# ---- Design output -------------------------------------------------------------


class Subsystem(BaseModel):
    name: str  # e.g. "locomotion", "sensing", "power"
    purpose: str


class BOMLine(BaseModel):
    part_id: str
    quantity: int = Field(ge=1)
    subsystem: str
    reason: str  # why this part was chosen


class PowerConnection(BaseModel):
    """One power output feeding one power input, e.g. regulator VOUT -> servo V+."""

    source: str  # part id
    source_output: str  # name of one of the source's power_outputs
    load: str  # part id
    load_input: str  # name of one of the load's power_inputs
    quantity: int | None = Field(default=None, ge=1)  # units of the load fed; None = all
    # Which unit of the source feeds this (1-based). Required when the BOM has several.
    source_unit: int | None = Field(default=None, ge=1)


class SignalConnection(BaseModel):
    """A part providing an interface to another, e.g. PCA9685 pwm -> servo."""

    provider: str  # part id
    consumer: str  # part id
    interface: InterfaceType
    quantity: int | None = Field(default=None, ge=1)  # consumer units served; None = all


class OutputSetting(BaseModel):
    """The voltage an adjustable output (e.g. an LM2596 buck) is set to before use."""

    part_id: str
    output: str  # name of one of the part's power_outputs
    voltage: float = Field(gt=0)
    unit: int | None = Field(default=None, ge=1)  # which unit; None = every unit


class PowerLoad(BaseModel):
    part_id: str
    input: str  # name of the load's power input
    quantity: int  # units of the load this source unit feeds


class PowerStep(BaseModel):
    """One supply (one unit of it) and everything it feeds, as the verifier checked it.

    Generated from the verified power_connections, never from model text, so these are
    the power wiring instructions the builder can rely on.
    """

    source: str  # part id
    source_output: str
    source_unit: int | None  # set when the BOM has several units of the source
    voltage: str  # what the loads see, e.g. "5V", "6.4-8.4V", or "5V (set)"
    loads: list[PowerLoad]
    peak_ma: float  # worst-case draw of everything downstream
    max_ma: float  # what the output can supply
    max_estimated: bool = False  # max_ma is an estimate, not a rating


class Issue(BaseModel):
    """A verifier finding. Errors send the design back; warnings ship with it."""

    check: str  # e.g. "power_current", "logic_level"
    severity: Literal["error", "warning"]
    message: str


class Design(BaseModel):
    project: str
    subsystems: list[Subsystem]
    bom_lines: list[BOMLine]
    power_connections: list[PowerConnection] = []
    signal_connections: list[SignalConnection] = []
    output_settings: list[OutputSetting] = []  # one per adjustable output in use
    notes: list[str] = []  # free-text builder notes from the agent; power wiring is power_steps
    warnings: list[Issue] = []  # verifier warnings (non-blocking)
    power_steps: list[PowerStep] = []  # generated from verified connections on acceptance
    total_cost_usd: float  # catalog parts only; notes may list other things to buy
    budget_usd: float | None = None  # the budget it was checked against, if there was one

    @model_validator(mode="after")
    def _merge_signal_rows(self) -> "Design":
        """Rows naming the same provider, consumer, and interface become one row whose
        quantity is their total ("Pico pwm -> 1 DRV8833" twice is "-> 2 DRV8833"), so
        the verifier, the UI, and the evals all see one row per link. Rows that all
        mean every unit (quantity None) are the same row repeated; otherwise None counts
        as every unit of the consumer on the BOM. The total is kept explicit, even above
        the BOM count, so the verifier can flag over-allocation."""
        groups: dict[tuple[str, str, InterfaceType], list[SignalConnection]] = {}
        for c in self.signal_connections:
            groups.setdefault((c.provider, c.consumer, c.interface), []).append(c)
        if all(len(rows) == 1 for rows in groups.values()):
            return self
        counts: dict[str, int] = {}
        for b in self.bom_lines:
            counts[b.part_id] = counts.get(b.part_id, 0) + b.quantity
        merged: list[SignalConnection] = []
        for (provider, consumer, interface), rows in groups.items():
            quantity: int | None = None
            if any(r.quantity is not None for r in rows):
                units = counts.get(consumer, 0)
                quantity = sum(r.quantity or units for r in rows)
            merged.append(
                SignalConnection(
                    provider=provider, consumer=consumer, interface=interface, quantity=quantity
                )
            )
        self.signal_connections = merged
        return self


class RunStats(BaseModel):
    """How the agent got there: model calls, tokens, and how often it was sent back."""

    model: str
    iterations: int = 0  # model calls made
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    rejected_submissions: int = 0  # final answers (designs or infeasibility reports) sent back
    verification_rounds: int = 0  # times the verifier ran
    power_checks: int = 0  # check_power dry runs (not submissions)


class PartQuantity(BaseModel):
    part_id: str
    quantity: int = Field(ge=1)


class Infeasibility(BaseModel):
    """The agent's verified conclusion that the catalog can't meet the request.

    over_budget: minimum_parts are parts the request needs, and code checks that their
    catalog prices add up to more than the budget. not_in_catalog: `missing` names what
    the catalog doesn't carry; code can't prove an absence, so this one rests on the
    model's searches.
    """

    reason: Literal["over_budget", "not_in_catalog"]
    explanation: str
    minimum_parts: list[PartQuantity] = []
    minimum_cost_usd: float | None = None  # computed from catalog prices
    budget_usd: float | None = None
    missing: list[str] = []


class DesignResult(BaseModel):
    """Exactly one of design (a verified parts list) or infeasible is set."""

    design: Design | None = None
    infeasible: Infeasibility | None = None
    stats: RunStats

    @model_validator(mode="after")
    def _one_outcome(self) -> "DesignResult":
        if (self.design is None) == (self.infeasible is None):
            raise ValueError("a result has exactly one of design or infeasible")
        return self


class DesignRequest(BaseModel):
    prompt: str = Field(min_length=10, max_length=2000)
    budget_usd: float | None = Field(default=None, gt=0)
