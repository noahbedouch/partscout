from typing import Any

import pytest

from app.catalog import Catalog
from app.models import Design, Interface, InterfaceType, Issue
from app.verify import infer_budget, power_steps, verify_design
from app.verify.context import Context
from app.verify.power import PowerChecker
from tests.designs import line, power, quadruped, robot_car, signal, submission


def build(sub: dict[str, Any], catalog: Catalog) -> Design:
    total = sum(
        catalog.get(b["part_id"]).price_usd * b["quantity"]  # type: ignore[union-attr]
        for b in sub["bom_lines"]
    )
    return Design.model_validate({**sub, "project": "test", "total_cost_usd": round(total, 2)})


def check(
    sub: dict[str, Any], catalog: Catalog, budget: float | None = None
) -> tuple[list[Issue], list[Issue]]:
    issues = verify_design(build(sub, catalog), catalog, budget)
    return (
        [i for i in issues if i.severity == "error"],
        [i for i in issues if i.severity == "warning"],
    )


def checks(issues: list[Issue]) -> set[str]:
    return {i.check for i in issues}


# ---- whole designs ---------------------------------------------------------------


def test_robot_car_passes(catalog: Catalog) -> None:
    errors, warnings = check(robot_car(), catalog)
    assert errors == []
    # A single 18650 cell (2.5-4.2V) sags below the DRV8833's and TT motor's minimums.
    assert checks(warnings) == {"voltage", "motor_voltage"}


def lipo_car() -> dict[str, Any]:
    """Robot car with its DRV8833 on a 2S LiPo (up to 8.4V) and the Pico on a 5V buck:
    the 3-6V TT motors get the pack's full voltage. The design from the live eval."""
    sub = robot_car()
    sub["bom_lines"][3] = line("lipo-2s-2200-25c")
    sub["bom_lines"].append(line("pololu-d24v22f5"))
    sub["power_connections"] = [
        power("lipo-2s-2200-25c", "Pack", "pololu-d24v22f5", "VIN"),
        power("pololu-d24v22f5", "VOUT", "raspberry-pi-pico", "VSYS pin"),
        power("lipo-2s-2200-25c", "Pack", "adafruit-drv8833", "VM (motor supply)"),
    ]
    return sub


def test_motor_over_voltage_is_an_error(catalog: Catalog) -> None:
    errors, _ = check(lipo_car(), catalog)
    (err,) = [e for e in errors if e.check == "motor_voltage"]
    assert "voltage too high" in err.message and "8.4V" in err.message


def test_motor_voltage_is_checked_without_a_driver_current_rating(catalog: Catalog) -> None:
    drv = catalog.get("adafruit-drv8833")
    assert drv is not None
    attrs = {
        k: v
        for k, v in drv.specs.attributes.items()
        if k not in ("max_current_per_channel_ma", "peak_current_per_channel_ma")
    }
    unrated = drv.model_copy(update={"specs": drv.specs.model_copy(update={"attributes": attrs})})
    parts = [unrated if p.id == drv.id else p for p in catalog.all()]
    errors, _ = check(lipo_car(), Catalog(parts))
    assert any(e.check == "motor_voltage" for e in errors)


def test_quadruped_overloads_single_regulator(catalog: Catalog) -> None:
    errors, _ = check(quadruped(regulators=1), catalog)
    assert checks(errors) == {"power_current"}
    msg = errors[0].message
    assert "pololu-d36v50f5" in msg and "5.50A" in msg
    assert "12x towerpro-mg90s 8.40A" in msg


def test_quadruped_with_two_regulators_passes(catalog: Catalog) -> None:
    errors, warnings = check(quadruped(regulators=2), catalog, budget=250)
    assert errors == []
    assert warnings == []


# ---- power -----------------------------------------------------------------------


def test_voltage_too_high(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["power_connections"][1] = power("lipo-2s-2200-25c", "Pack", "towerpro-mg90s", "V+")
    errors, _ = check(sub, catalog)
    voltage = [e for e in errors if e.check == "voltage"]
    assert voltage and "voltage too high" in voltage[0].message


def test_unpowered_part(catalog: Catalog) -> None:
    sub = robot_car()
    sub["power_connections"].pop(0)  # nothing powers the Pico
    errors, _ = check(sub, catalog)
    assert any(e.check == "power_missing" and "raspberry-pi-pico" in e.message for e in errors)


def test_multi_rail_part_needs_every_input(catalog: Catalog) -> None:
    sub = robot_car()
    sub["bom_lines"][1] = line("sparkfun-tb6612fng")
    sub["power_connections"][1] = power(
        "samsung-18650-25r", "Cell", "sparkfun-tb6612fng", "VCC (logic)"
    )
    sub["signal_connections"] = [
        signal("raspberry-pi-pico", "sparkfun-tb6612fng", "pwm"),
        signal("raspberry-pi-pico", "sparkfun-tb6612fng", "gpio"),
        signal("sparkfun-tb6612fng", "adafruit-tt-motor-200rpm", "dc_motor"),
    ]
    errors, _ = check(sub, catalog)
    missing = [e for e in errors if e.check == "power_missing"]
    assert len(missing) == 1 and "VM (motor supply)" in missing[0].message


def test_unknown_output_name_lists_valid_names(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["power_connections"][1]["source_output"] = "5V OUT"
    errors, _ = check(sub, catalog)
    wiring = [e for e in errors if e.check == "power_wiring"]
    assert wiring and "['VOUT']" in wiring[0].message


def test_regulator_input_current_accounts_for_voltage_step_down(catalog: Catalog) -> None:
    ctx = Context.build(build(quadruped(2), catalog), catalog)
    checker = PowerChecker(ctx)
    checker.resolve_edges()
    checker.check_voltages()
    lipo = catalog.get("lipo-2s-2200-25c")
    assert lipo is not None
    battery_load = checker.output_load(lipo, lipo.specs.power_outputs[0], 1, frozenset())
    # 8.55A peak at 5V through a 90%-efficient buck from a 6.4V (empty) pack.
    regulator_out = 12 * 700 + 100 + 10 + 40
    assert battery_load.peak == pytest.approx(regulator_out * 5.0 / (6.4 * 0.9) + 2 * 2)


def buck_car(setting: float | None = 5.0, battery: str = "lipo-2s-2200-25c") -> dict[str, Any]:
    """Robot car whose Pico runs from an LM2596 buck, set (or not) to `setting` volts.
    Its motors are 9V-rated gearmotors, so the battery can feed the driver directly."""
    out = "Pack" if battery.startswith("lipo") else "Cell"
    sub = robot_car()
    gear = "pololu-micro-metal-gearmotor-100-1-hp"
    sub["bom_lines"][2] = line(gear, 2)
    sub["signal_connections"][1] = signal("adafruit-drv8833", gear, "dc_motor")
    sub["bom_lines"].append(line("lm2596-buck-module"))
    sub["bom_lines"][3] = line(battery)
    sub["power_connections"] = [
        power(battery, out, "lm2596-buck-module", "IN+"),
        power("lm2596-buck-module", "OUT+ (adjustable)", "raspberry-pi-pico", "VSYS pin"),
        power(battery, out, "adafruit-drv8833", "VM (motor supply)"),
    ]
    if setting is not None:
        sub["output_settings"] = [
            {"part_id": "lm2596-buck-module", "output": "OUT+ (adjustable)", "voltage": setting}
        ]
    return sub


def test_adjustable_regulator_needs_an_output_setting(catalog: Catalog) -> None:
    errors, _ = check(buck_car(None), catalog)
    assert [e.check for e in errors] == ["output_setting"]
    assert "between 1.8V and 5.5V" in errors[0].message


def test_output_setting_is_the_voltage_checked(catalog: Catalog) -> None:
    errors, warnings = check(buck_car(5.0), catalog)
    assert errors == []
    # 5.0V + 1.5V dropout = 6.5V: fine at 7.4V nominal, short when the 2S pack hits 6.4V.
    assert any("drops below 5V" in w.message for w in warnings)


def test_output_setting_outside_load_range_is_an_error(catalog: Catalog) -> None:
    errors, _ = check(buck_car(6.0), catalog)
    assert any("voltage too high" in e.message and "set to 6V" in e.message for e in errors)


def test_output_setting_needs_dropout_headroom(catalog: Catalog) -> None:
    # 3.3V + 1.5V dropout = 4.8V, more than a 3.6V Li-ion cell gives.
    errors, _ = check(buck_car(3.3, battery="samsung-18650-25r"), catalog)
    assert any("can't output 3.3V" in e.message for e in errors)


def test_output_setting_for_an_unused_output_is_an_error(catalog: Catalog) -> None:
    sub = buck_car(5.0)
    sub["power_connections"] = [
        c for c in sub["power_connections"] if c["source"] != "lm2596-buck-module"
    ]
    sub["power_connections"].append(
        power("lipo-2s-2200-25c", "Pack", "raspberry-pi-pico", "VSYS pin")
    )
    errors, _ = check(sub, catalog)
    assert any("feeds nothing" in e.message for e in errors)


def test_headroom_uses_an_upstream_regulators_setting(catalog: Catalog) -> None:
    # LM2596 #1 set to 5V feeds LM2596 #2 set to 4V: 4V + 1.5V dropout needs 5.5V.
    sub = buck_car(5.0)
    sub["bom_lines"][-1] = line("lm2596-buck-module", 2)
    sub["power_connections"] = [
        power("lipo-2s-2200-25c", "Pack", "lm2596-buck-module", "IN+", 1, unit=None),
        power("lm2596-buck-module", "OUT+ (adjustable)", "lm2596-buck-module", "IN+", 1, unit=1),
        power("lm2596-buck-module", "OUT+ (adjustable)", "raspberry-pi-pico", "VSYS pin", unit=2),
        power("lipo-2s-2200-25c", "Pack", "adafruit-drv8833", "VM (motor supply)"),
    ]
    sub["output_settings"] = [
        {"part_id": "lm2596-buck-module", "output": "OUT+ (adjustable)", "voltage": 5.0, "unit": 1},
        {"part_id": "lm2596-buck-module", "output": "OUT+ (adjustable)", "voltage": 4.0, "unit": 2},
    ]
    errors, _ = check(sub, catalog)
    assert any(
        "can't output 4V from lm2596-buck-module #1 (set to 5V)" in e.message for e in errors
    )


@pytest.mark.parametrize(
    "note",
    [
        "Set the LM2596 trim pot to 5.5V with a multimeter before connecting.",
        "Set the regulator to 5.5V first.",
        "Adjust it to 5 V before wiring.",  # even the verified value: settings are the one source
    ],
)
def test_notes_cant_give_voltages_to_set(catalog: Catalog, note: str) -> None:
    sub = buck_car(5.0)
    sub["notes"] = [note]
    errors, _ = check(sub, catalog)
    assert any("belong only in output_settings" in e.message for e in errors)


def test_notes_may_mention_other_voltages(catalog: Catalog) -> None:
    sub = buck_car(5.0)
    sub["notes"] = ["The LM2596 runs from the 7.4V pack; connect the Pico to its output."]
    errors, _ = check(sub, catalog)
    assert errors == []


def test_output_setting_on_a_fixed_regulator_is_an_error(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["output_settings"] = [{"part_id": "pololu-d36v50f5", "output": "VOUT", "voltage": 5.0}]
    errors, _ = check(sub, catalog)
    assert any(e.check == "output_setting" and "fixed" in e.message for e in errors)


def test_output_setting_outside_regulator_range_or_units(catalog: Catalog) -> None:
    sub = buck_car(None)
    sub["output_settings"] = [
        {"part_id": "lm2596-buck-module", "output": "OUT+ (adjustable)", "voltage": 40},
        {"part_id": "lm2596-buck-module", "output": "OUT+ (adjustable)", "voltage": 5, "unit": 2},
    ]
    errors, _ = check(sub, catalog)
    messages = " ".join(e.message for e in errors)
    assert "not 40V" in messages and "unit 2" in messages


def test_adjustable_regulator_with_incompatible_loads(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["bom_lines"].append(line("lm2596-buck-module"))
    sub["bom_lines"].append(line("esp32-devkitc-v4"))
    sub["power_connections"] += [
        power("lipo-2s-2200-25c", "Pack", "lm2596-buck-module", "IN+"),
        power("lm2596-buck-module", "OUT+ (adjustable)", "towerpro-mg90s", "V+", 1),
        power(
            "lm2596-buck-module",
            "OUT+ (adjustable)",
            "esp32-devkitc-v4",
            "3V3 pin (bypasses regulator)",
        ),
    ]
    errors, _ = check(sub, catalog)
    assert any(e.check == "voltage" and "no single setting" in e.message for e in errors)


def test_power_loop_is_caught(catalog: Catalog) -> None:
    sub = robot_car()
    sub["bom_lines"].append(line("pololu-d24v22f5"))
    sub["power_connections"].append(power("pololu-d24v22f5", "VOUT", "pololu-d24v22f5", "VIN"))
    errors, _ = check(sub, catalog)
    assert any("power loop" in e.message for e in errors)


def test_motor_powered_directly_is_ignored_with_warning(catalog: Catalog) -> None:
    sub = robot_car()
    sub["power_connections"].append(
        power("samsung-18650-25r", "Cell", "adafruit-tt-motor-200rpm", "Motor terminals")
    )
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert any("gets power through its motor driver" in w.message for w in warnings)


def test_weak_battery_runtime_warning(catalog: Catalog) -> None:
    sub = submission(
        [line("lipo-2s-2200-25c"), line("pololu-d36v50f5", 2), line("towerpro-mg996r", 20)],
        [
            power("lipo-2s-2200-25c", "Pack", "pololu-d36v50f5", "VIN"),
            power("pololu-d36v50f5", "VOUT", "towerpro-mg996r", "V+", 10, unit=1),
            power("pololu-d36v50f5", "VOUT", "towerpro-mg996r", "V+", 10, unit=2),
        ],
        [],
    )
    _, warnings = check(sub, catalog)
    runtime = [w for w in warnings if w.check == "battery_runtime"]
    assert runtime and "lasts only about" in runtime[0].message


def test_battery_sag_below_minimum_warns(catalog: Catalog) -> None:
    errors, warnings = check(robot_car(), catalog)
    assert errors == []
    assert any("may cut out" in w.message and "adafruit-drv8833" in w.message for w in warnings)


def test_voltage_far_too_low_is_an_error(catalog: Catalog) -> None:
    sub = submission(
        [line("samsung-18650-25r"), line("pololu-d24v22f5")],
        [power("samsung-18650-25r", "Cell", "pololu-d24v22f5", "VIN")],
        [],
    )
    errors, _ = check(sub, catalog)
    assert any("voltage too low" in e.message for e in errors)


# ---- per-unit supplies -----------------------------------------------------------


def two_regulators_feeding(load: str, load_input: str, *conns: dict[str, Any]) -> dict[str, Any]:
    return submission(
        [line("lipo-2s-2200-25c"), line("pololu-d24v22f5", 2), line(load)],
        [power("lipo-2s-2200-25c", "Pack", "pololu-d24v22f5", "VIN"), *conns],
        [],
    )


def test_pooled_supplies_need_unit_assignment(catalog: Catalog) -> None:
    errors, _ = check(quadruped(regulators=2, assign_units=False), catalog)
    wiring = [e for e in errors if e.check == "power_wiring"]
    assert len(wiring) == 1  # one hint per source, not one per connection
    assert "set source_unit (1-2)" in wiring[0].message
    # The connections still count as wiring: no "no power connection" follow-ons.
    assert checks(errors) == {"power_wiring"}


def test_missing_rail_unit_is_one_error(catalog: Catalog) -> None:
    # Live eval c1ac5c: two boards, servo rail connection with no source_unit, and a note
    # about the V+ terminals. Only the missing unit is wrong.
    sub = rail_quad(2)
    sub["power_connections"] = [
        c for c in sub["power_connections"] if c["load"] != "towerpro-mg90s"
    ] + [power("adafruit-pca9685", RAIL, "towerpro-mg90s", "V+", 12)]
    sub["notes"] = [
        "Each regulator feeds one PCA9685 V+ terminal block: regulator 1 feeds driver 1 and "
        "the Pico VSYS, regulator 2 feeds driver 2."
    ]
    errors, _ = check(sub, catalog)
    assert [e.message for e in errors] == [
        "the BOM has 2 adafruit-pca9685; set source_unit (1-2), the unit each comes from, on "
        "these power_connections out of it: #7 adafruit-pca9685 'Servo headers (V+ rail)' -> "
        "12x towerpro-mg90s 'V+'. One load unit can't draw from two separate supplies."
    ]


def test_missing_unit_error_names_each_connection(catalog: Catalog) -> None:
    # Live eval 6eca37, second submission: the feeds into the boards had units, the two
    # servo rows out of them didn't. The error names just those two rows.
    sub = rail_quad(2)
    for c in sub["power_connections"]:
        if c["source"] == "adafruit-pca9685":
            del c["source_unit"]
    rows = [
        i for i, c in enumerate(sub["power_connections"], 1) if c["source"] == "adafruit-pca9685"
    ]
    errors, _ = check(sub, catalog)
    (err,) = errors
    for row in rows:
        assert f"#{row} adafruit-pca9685 'Servo headers (V+ rail)' -> 6x towerpro-mg90s 'V+'" in (
            err.message
        )
    assert "pololu-d36v50f5" not in err.message


def test_missing_unit_on_an_adjustable_supply_keeps_its_setting(catalog: Catalog) -> None:
    sub = submission(
        [line("lipo-2s-2200-25c"), line("lm2596-buck-module", 2), line("raspberry-pi-pico")],
        [
            power("lipo-2s-2200-25c", "Pack", "lm2596-buck-module", "IN+"),
            power("lm2596-buck-module", "OUT+ (adjustable)", "raspberry-pi-pico", "VSYS pin"),
        ],
        [],
    )
    sub["output_settings"] = [
        {"part_id": "lm2596-buck-module", "output": "OUT+ (adjustable)", "voltage": 5}
    ]
    errors, _ = check(sub, catalog)
    assert [e.check for e in errors] == ["power_wiring"]


def test_indivisible_load_cant_use_two_supplies_capacity(catalog: Catalog) -> None:
    # A Pi 5 peaks at 3A; each D24V22F5 gives 2.5A. Two of them pool to 5A, but the Pi
    # draws from one regulator, so this must fail.
    sub = two_regulators_feeding(
        "raspberry-pi-5-4gb",
        "USB-C",
        power("pololu-d24v22f5", "VOUT", "raspberry-pi-5-4gb", "USB-C", unit=1),
    )
    errors, _ = check(sub, catalog)
    current = [e for e in errors if e.check == "power_current"]
    assert current and "pololu-d24v22f5 #1 'VOUT' can supply 2.50A" in current[0].message


def test_load_fed_from_both_units_is_rejected(catalog: Catalog) -> None:
    sub = two_regulators_feeding(
        "towerpro-mg90s",
        "V+",
        power("pololu-d24v22f5", "VOUT", "towerpro-mg90s", "V+", unit=1),
        power("pololu-d24v22f5", "VOUT", "towerpro-mg90s", "V+", unit=2),
    )
    errors, _ = check(sub, catalog)
    assert any(e.check == "power_excess" and "2 power feeds for 1" in e.message for e in errors)


def test_board_fed_through_two_inputs_is_rejected(catalog: Catalog) -> None:
    sub = robot_car()
    sub["bom_lines"].append(line("usb-c-5v-3a-psu"))
    sub["power_connections"].append(
        power("usb-c-5v-3a-psu", "USB-C 5V", "raspberry-pi-pico", "USB (VBUS)")
    )
    errors, _ = check(sub, catalog)
    assert any(e.check == "power_excess" and "raspberry-pi-pico" in e.message for e in errors)


def test_connection_quantity_above_bom_is_rejected(catalog: Catalog) -> None:
    sub = two_regulators_feeding(
        "towerpro-mg90s",
        "V+",
        power("pololu-d24v22f5", "VOUT", "towerpro-mg90s", "V+", 2, unit=1),
    )
    errors, _ = check(sub, catalog)
    assert any("feeds 2 towerpro-mg90s but the BOM has only 1" in e.message for e in errors)


def test_source_unit_out_of_range(catalog: Catalog) -> None:
    sub = two_regulators_feeding(
        "towerpro-mg90s",
        "V+",
        power("pololu-d24v22f5", "VOUT", "towerpro-mg90s", "V+", unit=3),
    )
    errors, _ = check(sub, catalog)
    assert any("source_unit 3" in e.message and "only 2" in e.message for e in errors)


def test_unbalanced_split_overloads_one_unit(catalog: Catalog) -> None:
    sub = quadruped(regulators=2)
    sub["power_connections"][1] = power(
        "pololu-d36v50f5", "VOUT", "towerpro-mg90s", "V+", 10, unit=1
    )
    sub["power_connections"][2] = power(
        "pololu-d36v50f5", "VOUT", "towerpro-mg90s", "V+", 2, unit=2
    )
    errors, _ = check(sub, catalog)
    current = [e for e in errors if e.check == "power_current"]
    assert len(current) == 1 and "pololu-d36v50f5 #1" in current[0].message


def test_battery_sees_each_regulator_units_actual_load(catalog: Catalog) -> None:
    # Two regulators, one heavily loaded: the battery feeding both must carry the sum,
    # with each unit's input current scaled from its own output.
    ctx = Context.build(build(quadruped(2), catalog), catalog)
    checker = PowerChecker(ctx)
    checker.resolve_edges()
    checker.check_voltages()
    reg = catalog.get("pololu-d36v50f5")
    assert reg is not None
    unit1 = checker.output_load(reg, reg.specs.power_outputs[0], 1, frozenset())
    unit2 = checker.output_load(reg, reg.specs.power_outputs[0], 2, frozenset())
    assert unit1.peak == 6 * 700
    assert unit2.peak == 6 * 700 + 150


# ---- motor drivers ---------------------------------------------------------------


def test_motor_stall_above_driver_continuous_rating_warns(catalog: Catalog) -> None:
    sub = robot_car()
    sub["bom_lines"][2] = line("pololu-micro-metal-gearmotor-100-1-hp", 2)
    sub["signal_connections"][1] = signal(
        "adafruit-drv8833", "pololu-micro-metal-gearmotor-100-1-hp", "dc_motor"
    )
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert "driver_current" in checks(warnings)


def test_stepper_needs_heatsink_on_a4988(catalog: Catalog) -> None:
    sub = submission(
        [
            line("arduino-uno-r3"),
            line("pololu-a4988"),
            line("nema17-17hs4401"),
            line("wall-adapter-12v-2a"),
        ],
        [
            power("wall-adapter-12v-2a", "Barrel 12V", "arduino-uno-r3", "VIN / barrel jack"),
            power("wall-adapter-12v-2a", "Barrel 12V", "pololu-a4988", "VMOT (motor supply)"),
            power("arduino-uno-r3", "3.3V pin", "pololu-a4988", "VDD (logic)"),
        ],
        [
            signal("arduino-uno-r3", "pololu-a4988", "gpio"),
            signal("pololu-a4988", "nema17-17hs4401", "stepper"),
        ],
    )
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert any("heatsink" in w.message for w in warnings)


# ---- signals ---------------------------------------------------------------------


def test_missing_interface(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["signal_connections"].pop(1)  # servos get no pwm
    errors, _ = check(sub, catalog)
    assert any(
        e.check == "interface_missing" and "12 of 12 towerpro-mg90s" in e.message for e in errors
    )


def test_interface_capacity(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["bom_lines"][2] = line("towerpro-mg90s", 18)
    errors, _ = check(sub, catalog)
    capacity = [e for e in errors if e.check == "interface_capacity"]
    assert capacity and "provides 16 pwm but 18" in capacity[0].message


def test_provider_must_offer_the_interface(catalog: Catalog) -> None:
    sub = robot_car()
    sub["signal_connections"][1] = signal(
        "raspberry-pi-pico", "adafruit-tt-motor-200rpm", "dc_motor"
    )
    errors, _ = check(sub, catalog)
    assert any("doesn't provide dc_motor" in e.message for e in errors)


def test_5v_sensor_on_3v3_controller_needs_level_shifter(catalog: Catalog) -> None:
    sub = robot_car()
    sub["bom_lines"].append(line("hc-sr04"))
    sub["bom_lines"].append(line("pololu-d24v22f5"))
    sub["bom_lines"][3] = line("lipo-2s-2200-25c")
    sub["power_connections"] = [
        power("lipo-2s-2200-25c", "Pack", "pololu-d24v22f5", "VIN"),
        power("pololu-d24v22f5", "VOUT", "raspberry-pi-pico", "VSYS pin"),
        power("pololu-d24v22f5", "VOUT", "hc-sr04", "VCC"),
        power("pololu-d24v22f5", "VOUT", "adafruit-drv8833", "VM (motor supply)"),
    ]
    sub["signal_connections"].append(signal("raspberry-pi-pico", "hc-sr04", "gpio"))
    errors, _ = check(sub, catalog)
    assert checks(errors) == {"logic_level"}

    sub["bom_lines"].append(line("sparkfun-logic-level-converter"))
    sub["power_connections"] += [
        power(
            "raspberry-pi-pico",
            "3V3(OUT) pin",
            "sparkfun-logic-level-converter",
            "LV (low side reference)",
        ),
        power(
            "pololu-d24v22f5", "VOUT", "sparkfun-logic-level-converter", "HV (high side reference)"
        ),
    ]
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert "logic_level" in checks(warnings)


def test_controller_pin_budget(catalog: Catalog) -> None:
    sub = submission(
        [line("arduino-uno-r3"), line("hc-sr04", 11), line("wall-adapter-12v-2a")],
        [
            power("wall-adapter-12v-2a", "Barrel 12V", "arduino-uno-r3", "VIN / barrel jack"),
        ],
        [signal("arduino-uno-r3", "hc-sr04", "gpio")],
    )
    errors, _ = check(sub, catalog)
    assert any(e.check == "pin_count" or e.check == "interface_capacity" for e in errors)


def test_duplicate_i2c_addresses_warn(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["bom_lines"][5] = line("adafruit-vl53l0x", 2)
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert any(w.check == "i2c_address" and "0x29" in w.message for w in warnings)


# ---- budget ----------------------------------------------------------------------


def test_over_budget(catalog: Catalog) -> None:
    errors, _ = check(quadruped(2), catalog, budget=100)
    budget = [e for e in errors if e.check == "budget"]
    assert budget and "catalog parts total" in budget[0].message
    assert "over the $100.00 budget" in budget[0].message


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("a quadruped robot under $250", 250),
        ("weather station, budget of $80", 80),
        ("robot arm, less than $1,200 total", 1200),
        ("max $45.50 please", 45.5),
        ("a line-following robot", None),
        ("I spent $30 last time on a car", None),
    ],
)
def test_infer_budget(prompt: str, expected: float | None) -> None:
    assert infer_budget(prompt) == expected


# ---- generated power wiring -------------------------------------------------------


def test_power_steps_follow_the_verified_split(catalog: Catalog) -> None:
    steps = power_steps(build(quadruped(2), catalog), catalog)
    by_source = {(s.source, s.source_unit): s for s in steps}
    battery = by_source[("lipo-2s-2200-25c", None)]
    assert battery.voltage == "6.4-8.4V"
    assert [(ld.part_id, ld.quantity) for ld in battery.loads] == [("pololu-d36v50f5", 2)]
    reg1 = by_source[("pololu-d36v50f5", 1)]
    assert [(ld.part_id, ld.quantity) for ld in reg1.loads] == [("towerpro-mg90s", 6)]
    assert (reg1.voltage, reg1.peak_ma, reg1.max_ma) == ("5V", 4200, 5500)
    reg2 = by_source[("pololu-d36v50f5", 2)]
    assert [(ld.part_id, ld.quantity) for ld in reg2.loads] == [
        ("towerpro-mg90s", 6),
        ("raspberry-pi-pico", 1),
    ]
    # 6 stalled servos, the Pico, and what the Pico's 3V3 pin feeds (PCA9685, VL53L0X).
    assert reg2.peak_ma == 6 * 700 + 100 + 10 + 40


def test_power_steps_show_the_output_setting(catalog: Catalog) -> None:
    steps = power_steps(build(buck_car(5.0), catalog), catalog)
    (buck,) = [s for s in steps if s.source == "lm2596-buck-module"]
    assert buck.voltage == "5V (set)"


@pytest.mark.parametrize(
    "note",
    [
        # Both from the live eval, contradicting a verified 6/6 and 2/2 split.
        "Servo power: wire both 5V regulators in parallel into the PCA9685 terminal block V+ "
        "and GND (regulator 1 feeds servos 1-6 side; tie their grounds together).",
        "Run the PCA9685 V+ terminal block from the same 5V rails (both regulators tied "
        "together on the servo rail is acceptable only if their grounds and outputs are "
        "common).",
        "Combine the two UBEC outputs together for more current.",
        "Tie both 5V outputs together and share ground.",
        "Connect the regulator outputs together.",
        "Join both regulator outputs.",
        "Tie the 3.3V outputs together.",
        "Connect both regulator outputs to the same V+ terminal.",
        "To avoid brownouts, wire both regulators in parallel.",
        "Wire the 5V buck in parallel with the second regulator.",
        "Put the two battery packs in parallel for longer runtime.",
    ],
)
def test_notes_cant_join_supply_outputs(catalog: Catalog, note: str) -> None:
    sub = quadruped(2)
    sub["notes"] = [note]
    errors, _ = check(sub, catalog)
    assert any(e.check == "power_wiring" and "join power outputs" in e.message for e in errors)


@pytest.mark.parametrize(
    "note",
    [
        "Tie all the grounds together: battery, both regulators, Pico and PCA9685.",
        "Share a common ground across battery, both regulators, Pico and sensors.",
        "Mount the two regulators side by side with airflow.",
        "Do not wire the regulators in parallel; each feeds its own servos.",
        "Connect the battery to both regulators' inputs.",
        "Tie the grounds of both 5V regulators together.",
        "Never connect their outputs together.",
        # Verbatim from live eval 26ed67: loads sharing one supply, not joined supplies.
        "The sensors are powered from the adapter's 5V output in parallel with the Uno.",
        "The Pico and the sensor are wired in parallel on regulator 1's output.",
    ],
)
def test_notes_may_tie_grounds(catalog: Catalog, note: str) -> None:
    sub = quadruped(2)
    sub["notes"] = [note]
    errors, _ = check(sub, catalog)
    assert errors == []


# ---- servo driver rail (pass-through power) -----------------------------------------

RAIL = "Servo headers (V+ rail)"
VPLUS = "V+ (servo rail)"


def rail_quad(boards: int = 2) -> dict[str, Any]:
    """12 servos plugged into PCA9685 headers. With two boards, each board's V+ rail
    gets its own regulator and carries 6 servos: the split the boards can actually do."""
    sub = quadruped(2)
    sub["bom_lines"][1] = line("adafruit-pca9685", boards)
    feeds = (
        [
            power("pololu-d36v50f5", "VOUT", "adafruit-pca9685", VPLUS, 1, unit=1),
            power("pololu-d36v50f5", "VOUT", "adafruit-pca9685", VPLUS, 1, unit=2),
        ]
        if boards == 2
        else [power("pololu-d36v50f5", "VOUT", "adafruit-pca9685", VPLUS, unit=1)]
    )
    servos = (
        [
            power("adafruit-pca9685", RAIL, "towerpro-mg90s", "V+", 6, unit=1),
            power("adafruit-pca9685", RAIL, "towerpro-mg90s", "V+", 6, unit=2),
        ]
        if boards == 2
        else [power("adafruit-pca9685", RAIL, "towerpro-mg90s", "V+")]
    )
    sub["power_connections"] = [
        power("lipo-2s-2200-25c", "Pack", "pololu-d36v50f5", "VIN"),
        *feeds,
        *servos,
        power("pololu-d36v50f5", "VOUT", "raspberry-pi-pico", "VSYS pin", unit=2),
        power("raspberry-pi-pico", "3V3(OUT) pin", "adafruit-pca9685", "VCC (logic)"),
        power("raspberry-pi-pico", "3V3(OUT) pin", "adafruit-vl53l0x", "VIN"),
    ]
    return sub


def test_two_boards_each_on_their_own_regulator_pass(catalog: Catalog) -> None:
    errors, warnings = check(rail_quad(2), catalog)
    assert errors == []
    # Six MG90Ss stalling at once is 4.2A, 84% of the rail's estimated 5A: flagged per
    # board, with no generic estimate note on top.
    rail_notes = [w.message for w in warnings if RAIL in w.message]
    assert rail_notes == [
        f"adafruit-pca9685 #{n} '{RAIL}' peaks at 4.20A, 84% of an estimated 5.00A limit that "
        "isn't a manufacturer rating; there's little margin, so consider splitting the load "
        "across more units or supplies"
        for n in (1, 2)
    ]
    steps = power_steps(build(rail_quad(2), catalog), catalog)
    rails = [st for st in steps if st.source_output == RAIL]
    assert [(st.source_unit, st.voltage, st.peak_ma, st.max_estimated) for st in rails] == [
        (1, "5V", 4200, True),
        (2, "5V", 4200, True),
    ]
    reg1 = next(st for st in steps if st.source == "pololu-d36v50f5" and st.source_unit == 1)
    # The regulator carries what its board's rail carries, plus nothing else.
    assert [(ld.part_id, ld.input) for ld in reg1.loads] == [("adafruit-pca9685", VPLUS)]
    assert reg1.peak_ma == 4200


def test_one_rail_fed_by_two_regulators_is_an_error(catalog: Catalog) -> None:
    sub = rail_quad(1)
    sub["power_connections"].insert(
        2, power("pololu-d36v50f5", "VOUT", "adafruit-pca9685", VPLUS, unit=2)
    )
    errors, _ = check(sub, catalog)
    assert any(e.check == "power_excess" and VPLUS in e.message for e in errors)


def test_twelve_servos_overload_one_rail(catalog: Catalog) -> None:
    errors, _ = check(rail_quad(1), catalog)
    overloaded = {e.message.split("'")[0].strip() for e in errors if e.check == "power_current"}
    assert overloaded == {"adafruit-pca9685", "pololu-d36v50f5 #1"}


def test_rail_in_use_needs_its_input_powered(catalog: Catalog) -> None:
    sub = rail_quad(1)
    sub["power_connections"] = [c for c in sub["power_connections"] if c["load_input"] != VPLUS]
    errors, _ = check(sub, catalog)
    assert any(e.check == "power_missing" and "which nothing feeds" in e.message for e in errors)


def test_two_boards_with_one_feed_cant_power_both_rails(catalog: Catalog) -> None:
    sub = rail_quad(2)
    sub["power_connections"].pop(2)  # drop regulator #2 -> board V+
    errors, _ = check(sub, catalog)
    assert any("fed for 1 of 2 units" in e.message for e in errors)


def test_rail_voltage_comes_from_its_feed(catalog: Catalog) -> None:
    sub = rail_quad(1)
    sub["power_connections"][1] = power("lipo-2s-2200-25c", "Pack", "adafruit-pca9685", VPLUS)
    errors, _ = check(sub, catalog)
    # 8.4V on the 6V V+ input, and passed through to the 6V servos.
    too_high = [e.message for e in errors if "voltage too high" in e.message]
    assert any(VPLUS in m for m in too_high)
    assert any(RAIL in m and "6.4-8.4V" in m for m in too_high)


def test_unused_optional_rail_is_fine(catalog: Catalog) -> None:
    # The original quadruped powers servos straight from the regulators: V+ stays empty.
    errors, _ = check(quadruped(2), catalog)
    assert errors == []


def test_note_routing_through_an_unused_rail_is_an_error(catalog: Catalog) -> None:
    # Verbatim from the live eval: the servos are wired straight to the regulators.
    sub = quadruped(2)
    sub["notes"] = [
        "Servo power comes from the two 5V bucks through the PCA9685's servo supply "
        "terminal block. Keep each buck's servo group on its own wiring."
    ]
    errors, _ = check(sub, catalog)
    assert any("describes power on adafruit-pca9685's rail" in e.message for e in errors)


@pytest.mark.parametrize(
    "note",
    [
        # Verbatim from live eval 391aca, where it got a correct design rejected.
        "The PCA9685's V+ servo terminal is left unused because the servos are powered "
        "directly from the regulators.",
        "Leave the PCA9685's V+ terminal block unconnected.",
        "Nothing connects to the PCA9685 servo terminal; the servos get power elsewhere.",
        "The servos are not powered through the PCA9685's V+ rail.",
        "Do not connect anything to the PCA9685 V+ terminal.",
        # Verbatim from live eval 3f7aa4, where it got a correct design rejected.
        "Servo power comes straight from the regulators, not the PCA9685 V+ terminal, so "
        "leave the PCA9685 V+ terminal block empty.",
        "The servos are powered from the bucks, not from the PCA9685 servo rail.",
        # Verbatim from live eval 035421, where it got a correct design rejected.
        "Each MG996R has its own dedicated 5V UBEC, so the servos are not driven from the "
        "PCA9685 V+ rail",
        "Servo current is not drawn from the PCA9685 V+ terminal.",
        "The servos are not supplied by the PCA9685 V+ rail.",
    ],
)
def test_note_saying_an_unused_rail_is_unused_is_fine(catalog: Catalog, note: str) -> None:
    sub = quadruped(2)
    sub["notes"] = [note]
    errors, _ = check(sub, catalog)
    assert errors == []


def test_note_saying_servos_are_not_powered_directly_routes_through_the_rail(
    catalog: Catalog,
) -> None:
    sub = quadruped(2)
    sub["notes"] = ["The servos are not powered directly but through the PCA9685's V+ terminal."]
    errors, _ = check(sub, catalog)
    assert any("no power connection uses that rail" in e.message for e in errors)


ROUTED_WITH_OTHER_UNUSED_WORDS = (
    "Leave unused channels disconnected while powering servos through the PCA9685 V+ terminal."
)


def test_unused_words_about_something_else_still_route_through_the_rail(
    catalog: Catalog,
) -> None:
    # "unused" is about the channels: the note sends servo power through the rail.
    sub = quadruped(2)
    sub["notes"] = [ROUTED_WITH_OTHER_UNUSED_WORDS]
    errors, _ = check(sub, catalog)
    assert any("no power connection uses that rail" in e.message for e in errors)
    sub = rail_quad(2)
    sub["notes"] = [ROUTED_WITH_OTHER_UNUSED_WORDS]
    errors, _ = check(sub, catalog)
    assert errors == []


def test_negated_rail_mention_contradicts_a_used_rail(catalog: Catalog) -> None:
    sub = rail_quad(2)
    sub["notes"] = ["Servo power comes from the regulators, not the PCA9685 V+ terminal."]
    errors, _ = check(sub, catalog)
    assert any("your power connections do use that rail" in e.message for e in errors)


def test_rail_mention_after_not_with_more_words_still_routes(catalog: Catalog) -> None:
    # "not only ... but the V+ terminal": the rail fragment isn't a negated mention.
    sub = quadruped(2)
    sub["notes"] = ["Power comes not from the Pico but through the PCA9685 V+ terminal."]
    errors, _ = check(sub, catalog)
    assert any("no power connection uses that rail" in e.message for e in errors)


def test_not_driven_from_the_rail_contradicts_a_used_rail(catalog: Catalog) -> None:
    sub = rail_quad(2)
    sub["notes"] = ["The servos are not driven from the PCA9685 V+ rail."]
    errors, _ = check(sub, catalog)
    assert any("your power connections do use that rail" in e.message for e in errors)


def test_not_driven_directly_still_routes_through_the_rail(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["notes"] = ["The servos are not driven directly; they run off the PCA9685 V+ terminal."]
    errors, _ = check(sub, catalog)
    assert any("no power connection uses that rail" in e.message for e in errors)


def test_prohibition_on_the_rail_contradicts_a_used_rail(catalog: Catalog) -> None:
    sub = rail_quad(2)
    sub["notes"] = ["Do not connect anything to the PCA9685 V+ terminal."]
    errors, _ = check(sub, catalog)
    assert any("your power connections do use that rail" in e.message for e in errors)


def test_note_calling_a_used_rail_unused_is_an_error(catalog: Catalog) -> None:
    sub = rail_quad(2)
    sub["notes"] = ["The PCA9685's V+ terminal is left unused."]
    errors, _ = check(sub, catalog)
    assert any("your power connections do use that rail" in e.message for e in errors)


def test_note_putting_two_supplies_on_a_used_rail_is_an_error(catalog: Catalog) -> None:
    # Six servos on board #1's rail (regulator #1), six wired straight to regulator #2.
    sub = rail_quad(1)
    sub["power_connections"] = [
        c
        for c in sub["power_connections"]
        if not (c["source"] == "adafruit-pca9685" and c["load"] == "towerpro-mg90s")
    ]
    sub["power_connections"] += [
        power("adafruit-pca9685", RAIL, "towerpro-mg90s", "V+", 6),
        power("pololu-d36v50f5", "VOUT", "towerpro-mg90s", "V+", 6, unit=2),
    ]
    errors, _ = check(sub, catalog)
    assert errors == []
    sub["notes"] = [
        "Servo power comes from the two 5V bucks through the PCA9685's servo supply terminal block."
    ]
    errors, _ = check(sub, catalog)
    assert any("a rail takes exactly one supply" in e.message for e in errors)


def test_notes_about_the_boards_logic_power_are_fine(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["notes"] = ["Power the PCA9685 logic (VCC) from the Pico's 3.3V pin."]
    errors, _ = check(sub, catalog)
    assert errors == []


def test_note_about_a_rail_in_use_is_fine(catalog: Catalog) -> None:
    sub = rail_quad(2)
    sub["notes"] = ["Each PCA9685 gets its own regulator on its V+ terminal block."]
    errors, _ = check(sub, catalog)
    assert errors == []


def test_fed_by_must_name_an_input(catalog: Catalog) -> None:
    pca = catalog.get("adafruit-pca9685")
    assert pca is not None
    bad = pca.specs.model_dump()
    bad["power_outputs"][0]["fed_by"] = "nope"
    with pytest.raises(ValueError):
        type(pca.specs).model_validate(bad)


# ---- logic level follows the logic supply ----------------------------------------

VCC = "VCC (logic)"


def pan_tilt(vcc_source: tuple[str, str] = ("usb-c-5v-3a-psu", "USB-C 5V")) -> dict[str, Any]:
    """The pan-tilt design from live eval 0f5edd: a 3.3V Pi Zero 2 W drives a PCA9685
    over I2C, and the USB supply feeds the Pi, the board's VCC, and its servo rail."""
    return submission(
        [
            line("raspberry-pi-zero-2-w"),
            line("adafruit-pca9685"),
            line("usb-c-5v-3a-psu"),
            line("towerpro-sg90", 2),
        ],
        [
            power("usb-c-5v-3a-psu", "USB-C 5V", "raspberry-pi-zero-2-w", "micro-USB / 5V pin"),
            power(*vcc_source, "adafruit-pca9685", VCC),
            power("usb-c-5v-3a-psu", "USB-C 5V", "adafruit-pca9685", VPLUS),
            power("adafruit-pca9685", RAIL, "towerpro-sg90", "V+", 2),
        ],
        [
            signal("raspberry-pi-zero-2-w", "adafruit-pca9685", "i2c"),
            signal("adafruit-pca9685", "towerpro-sg90", "pwm", 2),
        ],
    )


def test_5v_logic_supply_on_a_3v3_bus_is_an_error(catalog: Catalog) -> None:
    errors, _ = check(pan_tilt(), catalog)
    (err,) = errors
    assert err.check == "logic_level"
    assert "adafruit-pca9685 (5V: its 'VCC (logic)' is fed 5.25V)" in err.message
    assert "Power adafruit-pca9685's 'VCC (logic)' from 3.3V" in err.message


def test_3v3_logic_supply_on_a_3v3_bus_passes(catalog: Catalog) -> None:
    # Same design, servo rail unchanged, VCC moved to the Pi's 3.3V pin.
    errors, warnings = check(pan_tilt(("raspberry-pi-zero-2-w", "3.3V pin")), catalog)
    assert errors == []
    assert "logic_level" not in checks(warnings)


def test_5v_logic_supply_with_a_5v_controller_passes(catalog: Catalog) -> None:
    sub = pan_tilt()
    sub["bom_lines"][0] = line("arduino-uno-r3")
    sub["power_connections"][0] = power(
        "usb-c-5v-3a-psu", "USB-C 5V", "arduino-uno-r3", "USB / 5V pin (regulated)"
    )
    sub["signal_connections"][0] = signal("arduino-uno-r3", "adafruit-pca9685", "i2c")
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert "logic_level" not in checks(warnings)


def test_one_board_of_two_on_5v_logic_supply_is_an_error(catalog: Catalog) -> None:
    # Whichever order the feeds come in, the board on 5V decides.
    for first_3v3 in (True, False):
        sub = rail_quad(2)
        sub["power_connections"] = [c for c in sub["power_connections"] if c["load_input"] != VCC]
        feeds = [
            power("raspberry-pi-pico", "3V3(OUT) pin", "adafruit-pca9685", VCC, 1),
            power("pololu-d36v50f5", "VOUT", "adafruit-pca9685", VCC, 1, unit=2),
        ]
        sub["power_connections"] += feeds if first_3v3 else feeds[::-1]
        errors, _ = check(sub, catalog)
        assert [e.check for e in errors] == ["logic_level"]
        assert "fed 5V" in errors[0].message


def test_logic_supply_must_name_an_input(catalog: Catalog) -> None:
    pca = catalog.get("adafruit-pca9685")
    assert pca is not None
    with pytest.raises(ValueError, match="logic_supply names unknown input"):
        pca.specs.model_validate({**pca.specs.model_dump(), "logic_supply": "VDD"})


def test_i2c_shifting_needs_two_channels_per_bus(catalog: Catalog) -> None:
    sub = pan_tilt()
    sub["bom_lines"].append(line("sparkfun-logic-level-converter"))
    sub["power_connections"] += [
        power(
            "raspberry-pi-zero-2-w",
            "3.3V pin",
            "sparkfun-logic-level-converter",
            "LV (low side reference)",
        ),
        power(
            "usb-c-5v-3a-psu",
            "USB-C 5V",
            "sparkfun-logic-level-converter",
            "HV (high side reference)",
        ),
    ]
    errors, warnings = check(sub, catalog)
    # Its 4 channels cover SDA and SCL. Routing through it isn't modeled: only a warning.
    assert errors == []
    assert any("route these signals through the level shifter" in w.message for w in warnings)

    shifter = catalog.get("sparkfun-logic-level-converter")
    assert shifter is not None
    one = shifter.specs.model_copy(
        update={"interfaces_provided": [Interface(type=InterfaceType.LEVEL_SHIFT, count=1)]}
    )
    parts = [
        shifter.model_copy(update={"specs": one}) if p.id == shifter.id else p
        for p in catalog.all()
    ]
    errors, _ = check(sub, Catalog(parts))
    assert any("2 signal lines need level shifting" in e.message for e in errors)


# ---- duplicate signal rows ---------------------------------------------------------


def four_wd(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The 4WD car from live eval 0f5edd: a Pico, two DRV8833s, four TT motors, one cell."""
    return submission(
        [
            line("raspberry-pi-pico"),
            line("adafruit-drv8833", 2),
            line("adafruit-tt-motor-200rpm", 4),
            line("samsung-18650-25r"),
        ],
        [
            power("samsung-18650-25r", "Cell", "raspberry-pi-pico", "VSYS pin"),
            power("samsung-18650-25r", "Cell", "adafruit-drv8833", "VM (motor supply)"),
        ],
        rows,
    )


def test_duplicate_signal_rows_merge_into_one(catalog: Catalog) -> None:
    # Verbatim rows from the live eval: each link listed twice, once per unit.
    sub = four_wd(
        [
            signal("raspberry-pi-pico", "adafruit-drv8833", "pwm", 1),
            signal("raspberry-pi-pico", "adafruit-drv8833", "pwm", 1),
            signal("adafruit-drv8833", "adafruit-tt-motor-200rpm", "dc_motor", 2),
            signal("adafruit-drv8833", "adafruit-tt-motor-200rpm", "dc_motor", 2),
        ]
    )
    design = build(sub, catalog)
    assert [(c.provider, c.consumer, c.quantity) for c in design.signal_connections] == [
        ("raspberry-pi-pico", "adafruit-drv8833", 2),
        ("adafruit-drv8833", "adafruit-tt-motor-200rpm", 4),
    ]
    errors, warnings = check(sub, catalog)
    assert errors == []
    messages = [w.message for w in warnings]
    assert len(messages) == len(set(messages))


def test_partial_duplicate_rows_sum(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["signal_connections"] = [
        c for c in sub["signal_connections"] if c["consumer"] != "towerpro-mg90s"
    ] + [signal("adafruit-pca9685", "towerpro-mg90s", "pwm", 5)] * 2
    design = build(sub, catalog)
    (servo_row,) = [c for c in design.signal_connections if c.consumer == "towerpro-mg90s"]
    assert servo_row.quantity == 10
    errors, _ = check(sub, catalog)
    assert any("2 of 12 towerpro-mg90s have no pwm" in e.message for e in errors)


def test_repeated_all_units_row_counts_once(catalog: Catalog) -> None:
    sub = quadruped(2)
    sub["signal_connections"].append(dict(sub["signal_connections"][-1]))
    before = len(quadruped(2)["signal_connections"])
    assert len(build(sub, catalog).signal_connections) == before
    errors, _ = check(sub, catalog)
    assert errors == []


def test_merged_rows_serving_more_units_than_the_bom_is_an_error(catalog: Catalog) -> None:
    sub = four_wd(
        [
            signal("raspberry-pi-pico", "adafruit-drv8833", "pwm"),
            signal("raspberry-pi-pico", "adafruit-drv8833", "pwm", 1),
            signal("adafruit-drv8833", "adafruit-tt-motor-200rpm", "dc_motor"),
        ]
    )
    errors, _ = check(sub, catalog)
    assert [e.message for e in errors] == [
        "raspberry-pi-pico -> adafruit-drv8833 pwm has quantity 3 but the BOM has only 2 "
        "adafruit-drv8833; quantity counts units of adafruit-drv8833, not pins (each unit "
        "already gets the 4 it requires)"
    ]


def test_units_served_by_several_providers_more_than_once_is_an_error(catalog: Catalog) -> None:
    # 12 servos on the PCA9685 plus one more assignment straight from the Pico.
    sub = quadruped(2)
    sub["signal_connections"].append(signal("raspberry-pi-pico", "towerpro-mg90s", "pwm", 1))
    errors, _ = check(sub, catalog)
    assert any("give pwm to 13 towerpro-mg90s but the BOM has 12" in e.message for e in errors)


def test_load_well_under_an_estimated_limit_gets_only_the_estimate_note(
    catalog: Catalog,
) -> None:
    # Two SG90s on the rail peak at 1.3A, 26% of the estimate.
    errors, warnings = check(pan_tilt(("raspberry-pi-zero-2-w", "3.3V pin")), catalog)
    assert errors == []
    current = [w.message for w in warnings if w.check == "power_current"]
    assert f"adafruit-pca9685 '{RAIL}' is checked against an estimated 5.00A limit" in " ".join(
        current
    )
    assert not any("little margin" in m for m in current)


def test_load_at_an_estimated_limit_passes_with_a_margin_warning(catalog: Catalog) -> None:
    # Live eval 40e687's robot arm: two MG996Rs (2.5A stall each) on one board, 5A of 5A.
    sub = pan_tilt(("raspberry-pi-zero-2-w", "3.3V pin"))
    sub["bom_lines"][3] = line("towerpro-mg996r", 2)
    sub["bom_lines"] += [line("pololu-d36v50f5"), line("lipo-2s-2200-25c")]
    sub["power_connections"][2:] = [
        power("lipo-2s-2200-25c", "Pack", "pololu-d36v50f5", "VIN"),
        power("pololu-d36v50f5", "VOUT", "adafruit-pca9685", VPLUS),
        power("adafruit-pca9685", RAIL, "towerpro-mg996r", "V+", 2),
    ]
    sub["signal_connections"][1] = signal("adafruit-pca9685", "towerpro-mg996r", "pwm", 2)
    errors, warnings = check(sub, catalog)
    assert errors == []
    expected = f"'{RAIL}' peaks at 5.00A, 100% of an estimated 5.00A"
    assert any(expected in w.message for w in warnings)


# ---- misnamed connections ----------------------------------------------------------


def test_misnamed_input_is_one_error(catalog: Catalog) -> None:
    # Live eval e70049: a regulator wired to 'IN+' (an LM2596 name) instead of 'VIN'.
    sub = lipo_car()
    sub["power_connections"][0] = power("lipo-2s-2200-25c", "Pack", "pololu-d24v22f5", "IN+")
    errors, _ = check(sub, catalog)
    wiring = [e.message for e in errors if e.check in ("power_wiring", "power_missing")]
    assert wiring == ["pololu-d24v22f5 has no power input 'IN+'; its inputs are ['VIN']"]


def test_misnamed_output_is_one_error(catalog: Catalog) -> None:
    sub = lipo_car()
    sub["power_connections"][1] = power(
        "pololu-d24v22f5", "5V OUT", "raspberry-pi-pico", "VSYS pin"
    )
    errors, _ = check(sub, catalog)
    wiring = [e.message for e in errors if e.check in ("power_wiring", "power_missing")]
    assert wiring == ["pololu-d24v22f5 has no power output '5V OUT'; its outputs are ['VOUT']"]


def test_misnamed_rail_feed_is_one_error(catalog: Catalog) -> None:
    sub = rail_quad(2)
    assert sub["power_connections"][1]["load_input"] == VPLUS
    sub["power_connections"][1] = power(
        "pololu-d36v50f5", "VOUT", "adafruit-pca9685", "V+", 1, unit=1
    )
    errors, _ = check(sub, catalog)
    assert [e.check for e in errors] == ["power_wiring"]


def test_misnamed_input_still_leaves_other_parts_unpowered(catalog: Catalog) -> None:
    # The typo excuses only the part it was aimed at.
    sub = lipo_car()
    sub["power_connections"][0] = power("lipo-2s-2200-25c", "Pack", "pololu-d24v22f5", "IN+")
    sub["power_connections"].pop(2)  # the DRV8833 motor supply, really missing
    errors, _ = check(sub, catalog)
    assert any("adafruit-drv8833 have no power connection" in e.message for e in errors)
    assert not any("pololu-d24v22f5 have no power connection" in e.message for e in errors)
