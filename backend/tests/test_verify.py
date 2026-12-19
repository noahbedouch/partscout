from typing import Any

import pytest

from app.catalog import MemoryCatalog
from app.models import Interface, InterfaceType, Issue, PowerStep
from app.verify import infer_budget, split_issues, verify, verify_design
from app.verify.power import PowerChecker
from tests.designs import line, power, priced, quadruped, robot_car, signal, submission


def check(
    sub: dict[str, Any], catalog: MemoryCatalog, budget: float | None = None
) -> tuple[list[Issue], list[Issue]]:
    return split_issues(verify_design(priced(sub, catalog), catalog, budget))


def steps_for(sub: dict[str, Any], catalog: MemoryCatalog) -> list[PowerStep]:
    """The power wiring steps an accepted design gets."""
    return verify(priced(sub, catalog), catalog, None).steps()


def checks(issues: list[Issue]) -> set[str]:
    return {i.check for i in issues}


def has(issues: list[Issue], *texts: str, check: str | None = None) -> bool:
    """Is there an issue whose message contains every one of `texts` (from `check`)?"""
    return any(
        (check is None or i.check == check) and all(t in i.message for t in texts) for i in issues
    )


def checker_for(sub: dict[str, Any], catalog: MemoryCatalog) -> PowerChecker:
    """The completed power checker for a design, to read the loads it computed."""
    return verify(priced(sub, catalog), catalog, None).power


def with_specs(catalog: MemoryCatalog, part_id: str, **updates: Any) -> MemoryCatalog:
    """The catalog with some of one part's specs replaced."""
    part = catalog.get(part_id)
    assert part is not None
    patched = part.model_copy(update={"specs": part.specs.model_copy(update=updates)})
    return MemoryCatalog([patched if p.id == part_id else p for p in catalog.all()])


# ---- whole designs ---------------------------------------------------------------


def test_robot_car_passes(catalog: MemoryCatalog) -> None:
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


def test_motor_over_voltage_is_an_error(catalog: MemoryCatalog) -> None:
    errors, _ = check(lipo_car(), catalog)
    (err,) = [e for e in errors if e.check == "motor_voltage"]
    assert "voltage too high" in err.message and "8.4V" in err.message


def test_motor_voltage_is_checked_without_a_driver_current_rating(catalog: MemoryCatalog) -> None:
    drv = catalog.get("adafruit-drv8833")
    assert drv is not None
    attrs = {
        k: v
        for k, v in drv.specs.attributes.items()
        if k not in ("max_current_per_channel_ma", "peak_current_per_channel_ma")
    }
    errors, _ = check(lipo_car(), with_specs(catalog, drv.id, attributes=attrs))
    assert "motor_voltage" in checks(errors)


def test_quadruped_overloads_single_regulator(catalog: MemoryCatalog) -> None:
    errors, _ = check(quadruped(regulators=1), catalog)
    assert checks(errors) == {"power_current"}
    msg = errors[0].message
    assert "pololu-d36v50f5" in msg and "5.50A" in msg
    assert "12x towerpro-mg90s 8.40A" in msg


def test_quadruped_with_two_regulators_passes(catalog: MemoryCatalog) -> None:
    errors, warnings = check(quadruped(regulators=2), catalog, budget=250)
    assert errors == []
    assert warnings == []


# ---- power -----------------------------------------------------------------------


def test_voltage_too_high(catalog: MemoryCatalog) -> None:
    sub = quadruped(2)
    sub["power_connections"][1] = power("lipo-2s-2200-25c", "Pack", "towerpro-mg90s", "V+")
    errors, _ = check(sub, catalog)
    voltage = [e for e in errors if e.check == "voltage"]
    assert voltage and "voltage too high" in voltage[0].message


def test_unpowered_part(catalog: MemoryCatalog) -> None:
    sub = robot_car()
    sub["power_connections"].pop(0)  # nothing powers the Pico
    errors, _ = check(sub, catalog)
    assert has(errors, "raspberry-pi-pico", check="power_missing")


def test_multi_rail_part_needs_every_input(catalog: MemoryCatalog) -> None:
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


def test_unknown_output_name_lists_valid_names(catalog: MemoryCatalog) -> None:
    sub = quadruped(2)
    sub["power_connections"][1]["source_output"] = "5V OUT"
    errors, _ = check(sub, catalog)
    wiring = [e for e in errors if e.check == "power_wiring"]
    assert wiring and "['VOUT']" in wiring[0].message


def test_regulator_input_current_accounts_for_voltage_step_down(catalog: MemoryCatalog) -> None:
    checker = checker_for(quadruped(2), catalog)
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


def test_adjustable_regulator_needs_an_output_setting(catalog: MemoryCatalog) -> None:
    errors, _ = check(buck_car(None), catalog)
    assert [e.check for e in errors] == ["output_setting"]
    assert "between 1.8V and 5.5V" in errors[0].message


def test_output_setting_is_the_voltage_checked(catalog: MemoryCatalog) -> None:
    errors, warnings = check(buck_car(5.0), catalog)
    assert errors == []
    # 5.0V + 1.5V dropout = 6.5V: fine at 7.4V nominal, short when the 2S pack hits 6.4V.
    assert has(warnings, "drops below 5V")


def test_output_setting_outside_load_range_is_an_error(catalog: MemoryCatalog) -> None:
    errors, _ = check(buck_car(6.0), catalog)
    assert has(errors, "voltage too high", "set to 6V")


def test_output_setting_needs_dropout_headroom(catalog: MemoryCatalog) -> None:
    # 3.3V + 1.5V dropout = 4.8V, more than a 3.6V Li-ion cell gives.
    errors, _ = check(buck_car(3.3, battery="samsung-18650-25r"), catalog)
    assert has(errors, "can't output 3.3V")


def test_output_setting_for_an_unused_output_is_an_error(catalog: MemoryCatalog) -> None:
    sub = buck_car(5.0)
    sub["power_connections"] = [
        c for c in sub["power_connections"] if c["source"] != "lm2596-buck-module"
    ]
    sub["power_connections"].append(
        power("lipo-2s-2200-25c", "Pack", "raspberry-pi-pico", "VSYS pin")
    )
    errors, _ = check(sub, catalog)
    assert has(errors, "feeds nothing")


def test_unused_settings_are_reported_the_same_in_any_order(catalog: MemoryCatalog) -> None:
    """The agent treats a word-for-word repeat of its last rejection as a stall, so the
    same mistakes must produce the same text however the settings are ordered."""
    sub = buck_car(None)
    sub["power_connections"] = [
        c for c in sub["power_connections"] if c["source"] != "lm2596-buck-module"
    ] + [power("lipo-2s-2200-25c", "Pack", "raspberry-pi-pico", "VSYS pin")]
    sub["bom_lines"][-1] = line("lm2596-buck-module", 3)
    settings = [
        {"part_id": "lm2596-buck-module", "output": "OUT+ (adjustable)", "voltage": 5, "unit": u}
        for u in (3, 1, 2)
    ]
    messages = []
    for order in (settings, settings[::-1]):
        sub["output_settings"] = order
        errors, _ = check(sub, catalog)
        messages.append([e.message for e in errors if "feeds nothing" in e.message])
    assert len(messages[0]) == 3
    assert messages[0] == messages[1]


def test_headroom_uses_an_upstream_regulators_setting(catalog: MemoryCatalog) -> None:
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
    assert has(errors, "can't output 4V from lm2596-buck-module #1 (set to 5V)")


@pytest.mark.parametrize(
    "note",
    [
        "Set the LM2596 trim pot to 5.5V with a multimeter before connecting.",
        "Set the regulator to 5.5V first.",
        "Adjust it to 5 V before wiring.",  # even the verified value: settings are the one source
    ],
)
def test_notes_cant_give_voltages_to_set(catalog: MemoryCatalog, note: str) -> None:
    sub = buck_car(5.0)
    sub["notes"] = [note]
    errors, _ = check(sub, catalog)
    assert has(errors, "belong only in output_settings")


def test_notes_may_mention_other_voltages(catalog: MemoryCatalog) -> None:
    sub = buck_car(5.0)
    sub["notes"] = ["The LM2596 runs from the 7.4V pack; connect the Pico to its output."]
    errors, _ = check(sub, catalog)
    assert errors == []


def test_output_setting_on_a_fixed_regulator_is_an_error(catalog: MemoryCatalog) -> None:
    sub = quadruped(2)
    sub["output_settings"] = [{"part_id": "pololu-d36v50f5", "output": "VOUT", "voltage": 5.0}]
    errors, _ = check(sub, catalog)
    assert has(errors, "fixed", check="output_setting")


def test_output_setting_outside_regulator_range_or_units(catalog: MemoryCatalog) -> None:
    sub = buck_car(None)
    sub["output_settings"] = [
        {"part_id": "lm2596-buck-module", "output": "OUT+ (adjustable)", "voltage": 40},
        {"part_id": "lm2596-buck-module", "output": "OUT+ (adjustable)", "voltage": 5, "unit": 2},
    ]
    errors, _ = check(sub, catalog)
    messages = " ".join(e.message for e in errors)
    assert "not 40V" in messages and "unit 2" in messages


def test_adjustable_regulator_with_incompatible_loads(catalog: MemoryCatalog) -> None:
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
    assert has(errors, "no single setting", check="voltage")


def test_power_loop_is_caught(catalog: MemoryCatalog) -> None:
    sub = robot_car()
    sub["bom_lines"].append(line("pololu-d24v22f5"))
    sub["power_connections"].append(power("pololu-d24v22f5", "VOUT", "pololu-d24v22f5", "VIN"))
    errors, _ = check(sub, catalog)
    assert has(errors, "power loop")


def test_motor_powered_directly_is_ignored_with_warning(catalog: MemoryCatalog) -> None:
    sub = robot_car()
    sub["power_connections"].append(
        power("samsung-18650-25r", "Cell", "adafruit-tt-motor-200rpm", "Motor terminals")
    )
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert has(warnings, "gets power through its motor driver")


def test_weak_battery_runtime_warning(catalog: MemoryCatalog) -> None:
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


def test_battery_sag_below_minimum_warns(catalog: MemoryCatalog) -> None:
    errors, warnings = check(robot_car(), catalog)
    assert errors == []
    assert has(warnings, "may cut out", "adafruit-drv8833")


def test_voltage_far_too_low_is_an_error(catalog: MemoryCatalog) -> None:
    sub = submission(
        [line("samsung-18650-25r"), line("pololu-d24v22f5")],
        [power("samsung-18650-25r", "Cell", "pololu-d24v22f5", "VIN")],
        [],
    )
    errors, _ = check(sub, catalog)
    assert has(errors, "voltage too low")


# ---- per-unit supplies -----------------------------------------------------------


def two_regulators_feeding(load: str, *conns: dict[str, Any]) -> dict[str, Any]:
    return submission(
        [line("lipo-2s-2200-25c"), line("pololu-d24v22f5", 2), line(load)],
        [power("lipo-2s-2200-25c", "Pack", "pololu-d24v22f5", "VIN"), *conns],
        [],
    )


def test_pooled_supplies_need_unit_assignment(catalog: MemoryCatalog) -> None:
    errors, _ = check(quadruped(regulators=2, assign_units=False), catalog)
    wiring = [e for e in errors if e.check == "power_wiring"]
    assert len(wiring) == 1  # one hint per source, not one per connection
    assert "set source_unit (1-2)" in wiring[0].message
    # The connections still count as wiring: no "no power connection" follow-ons.
    assert checks(errors) == {"power_wiring"}


def test_missing_rail_unit_is_one_error(catalog: MemoryCatalog) -> None:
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


def test_missing_unit_error_names_each_connection(catalog: MemoryCatalog) -> None:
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


def test_missing_unit_on_an_adjustable_supply_keeps_its_setting(catalog: MemoryCatalog) -> None:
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


def test_indivisible_load_cant_use_two_supplies_capacity(catalog: MemoryCatalog) -> None:
    # A Pi 5 peaks at 3A; each D24V22F5 gives 2.5A. Two of them pool to 5A, but the Pi
    # draws from one regulator, so this must fail.
    sub = two_regulators_feeding(
        "raspberry-pi-5-4gb",
        power("pololu-d24v22f5", "VOUT", "raspberry-pi-5-4gb", "USB-C", unit=1),
    )
    errors, _ = check(sub, catalog)
    current = [e for e in errors if e.check == "power_current"]
    assert current and "pololu-d24v22f5 #1 'VOUT' can supply 2.50A" in current[0].message


def test_load_fed_from_both_units_is_rejected(catalog: MemoryCatalog) -> None:
    sub = two_regulators_feeding(
        "towerpro-mg90s",
        power("pololu-d24v22f5", "VOUT", "towerpro-mg90s", "V+", unit=1),
        power("pololu-d24v22f5", "VOUT", "towerpro-mg90s", "V+", unit=2),
    )
    errors, _ = check(sub, catalog)
    assert has(errors, "2 power feeds for 1", check="power_excess")


def test_board_fed_through_two_inputs_is_rejected(catalog: MemoryCatalog) -> None:
    sub = robot_car()
    sub["bom_lines"].append(line("usb-c-5v-3a-psu"))
    sub["power_connections"].append(
        power("usb-c-5v-3a-psu", "USB-C 5V", "raspberry-pi-pico", "USB (VBUS)")
    )
    errors, _ = check(sub, catalog)
    assert has(errors, "raspberry-pi-pico", check="power_excess")


def test_connection_quantity_above_bom_is_rejected(catalog: MemoryCatalog) -> None:
    sub = two_regulators_feeding(
        "towerpro-mg90s",
        power("pololu-d24v22f5", "VOUT", "towerpro-mg90s", "V+", 2, unit=1),
    )
    errors, _ = check(sub, catalog)
    assert has(errors, "feeds 2 towerpro-mg90s but the BOM has only 1")


def test_source_unit_out_of_range(catalog: MemoryCatalog) -> None:
    sub = two_regulators_feeding(
        "towerpro-mg90s",
        power("pololu-d24v22f5", "VOUT", "towerpro-mg90s", "V+", unit=3),
    )
    errors, _ = check(sub, catalog)
    assert has(errors, "source_unit 3", "only 2")


def test_unbalanced_split_overloads_one_unit(catalog: MemoryCatalog) -> None:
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


def test_battery_sees_each_regulator_units_actual_load(catalog: MemoryCatalog) -> None:
    # Two regulators, one heavily loaded: the battery feeding both must carry the sum,
    # with each unit's input current scaled from its own output.
    checker = checker_for(quadruped(2), catalog)
    reg = catalog.get("pololu-d36v50f5")
    assert reg is not None
    unit1 = checker.output_load(reg, reg.specs.power_outputs[0], 1, frozenset())
    unit2 = checker.output_load(reg, reg.specs.power_outputs[0], 2, frozenset())
    assert unit1.peak == 6 * 700
    assert unit2.peak == 6 * 700 + 150


# ---- motor drivers ---------------------------------------------------------------


def test_motor_stall_above_driver_continuous_rating_warns(catalog: MemoryCatalog) -> None:
    sub = robot_car()
    sub["bom_lines"][2] = line("pololu-micro-metal-gearmotor-100-1-hp", 2)
    sub["signal_connections"][1] = signal(
        "adafruit-drv8833", "pololu-micro-metal-gearmotor-100-1-hp", "dc_motor"
    )
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert "driver_current" in checks(warnings)


def test_stepper_needs_heatsink_on_a4988(catalog: MemoryCatalog) -> None:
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
    assert has(warnings, "heatsink")


# ---- signals ---------------------------------------------------------------------


def test_missing_interface(catalog: MemoryCatalog) -> None:
    sub = quadruped(2)
    sub["signal_connections"].pop(1)  # servos get no pwm
    errors, _ = check(sub, catalog)
    assert has(errors, "12 of 12 towerpro-mg90s", check="interface_missing")


def test_interface_capacity(catalog: MemoryCatalog) -> None:
    sub = quadruped(2)
    sub["bom_lines"][2] = line("towerpro-mg90s", 18)
    errors, _ = check(sub, catalog)
    capacity = [e for e in errors if e.check == "interface_capacity"]
    assert capacity and "provides 16 pwm but 18" in capacity[0].message


def test_provider_must_offer_the_interface(catalog: MemoryCatalog) -> None:
    sub = robot_car()
    sub["signal_connections"][1] = signal(
        "raspberry-pi-pico", "adafruit-tt-motor-200rpm", "dc_motor"
    )
    errors, _ = check(sub, catalog)
    assert has(errors, "doesn't provide dc_motor")


def test_5v_sensor_on_3v3_controller_needs_level_shifter(catalog: MemoryCatalog) -> None:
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


def test_controller_pin_budget(catalog: MemoryCatalog) -> None:
    # The Uno's 20 I/O pins double as its 6 pwm and 6 adc. Each kind fits on its own
    # (14 gpio, 6 adc, 1 pwm), but together they need 21 pins.
    psu = ("usb-c-5v-3a-psu", "USB-C 5V")
    sub = submission(
        [
            line("arduino-uno-r3"),
            line("hc-sr04", 7),
            line("sharp-gp2y0a21yk0f", 6),
            line("towerpro-sg90"),
            line("usb-c-5v-3a-psu"),
        ],
        [
            power(*psu, "arduino-uno-r3", "USB / 5V pin (regulated)"),
            power(*psu, "hc-sr04", "VCC"),
            power(*psu, "sharp-gp2y0a21yk0f", "VCC"),
            power(*psu, "towerpro-sg90", "V+"),
        ],
        [
            signal("arduino-uno-r3", "hc-sr04", "gpio"),
            signal("arduino-uno-r3", "sharp-gp2y0a21yk0f", "adc"),
            signal("arduino-uno-r3", "towerpro-sg90", "pwm"),
        ],
    )
    errors, _ = check(sub, catalog)
    assert checks(errors) == {"pin_count"}
    assert has(errors, "has 20 I/O pins but the design uses 21")


def test_duplicate_i2c_addresses_warn(catalog: MemoryCatalog) -> None:
    sub = quadruped(2)
    sub["bom_lines"][5] = line("adafruit-vl53l0x", 2)
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert has(warnings, "0x29", check="i2c_address")


# ---- budget ----------------------------------------------------------------------


def test_over_budget(catalog: MemoryCatalog) -> None:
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


def test_power_steps_follow_the_verified_split(catalog: MemoryCatalog) -> None:
    steps = steps_for(quadruped(2), catalog)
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


def test_power_steps_show_the_output_setting(catalog: MemoryCatalog) -> None:
    steps = steps_for(buck_car(5.0), catalog)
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
def test_notes_cant_join_supply_outputs(catalog: MemoryCatalog, note: str) -> None:
    sub = quadruped(2)
    sub["notes"] = [note]
    errors, _ = check(sub, catalog)
    assert has(errors, "join power outputs", check="power_wiring")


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
def test_notes_may_tie_grounds(catalog: MemoryCatalog, note: str) -> None:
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
    if boards == 2:
        feeds = [
            power("pololu-d36v50f5", "VOUT", "adafruit-pca9685", VPLUS, 1, unit=u) for u in (1, 2)
        ]
        servos = [
            power("adafruit-pca9685", RAIL, "towerpro-mg90s", "V+", 6, unit=u) for u in (1, 2)
        ]
    else:
        feeds = [power("pololu-d36v50f5", "VOUT", "adafruit-pca9685", VPLUS, unit=1)]
        servos = [power("adafruit-pca9685", RAIL, "towerpro-mg90s", "V+")]
    sub["power_connections"] = [
        power("lipo-2s-2200-25c", "Pack", "pololu-d36v50f5", "VIN"),
        *feeds,
        *servos,
        power("pololu-d36v50f5", "VOUT", "raspberry-pi-pico", "VSYS pin", unit=2),
        power("raspberry-pi-pico", "3V3(OUT) pin", "adafruit-pca9685", "VCC (logic)"),
        power("raspberry-pi-pico", "3V3(OUT) pin", "adafruit-vl53l0x", "VIN"),
    ]
    return sub


def test_two_boards_each_on_their_own_regulator_pass(catalog: MemoryCatalog) -> None:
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
    steps = steps_for(rail_quad(2), catalog)
    rails = [st for st in steps if st.source_output == RAIL]
    assert [(st.source_unit, st.voltage, st.peak_ma, st.max_estimated) for st in rails] == [
        (1, "5V", 4200, True),
        (2, "5V", 4200, True),
    ]
    reg1 = next(st for st in steps if st.source == "pololu-d36v50f5" and st.source_unit == 1)
    # The regulator carries what its board's rail carries, plus nothing else.
    assert [(ld.part_id, ld.input) for ld in reg1.loads] == [("adafruit-pca9685", VPLUS)]
    assert reg1.peak_ma == 4200


def test_one_rail_fed_by_two_regulators_is_an_error(catalog: MemoryCatalog) -> None:
    sub = rail_quad(1)
    sub["power_connections"].insert(
        2, power("pololu-d36v50f5", "VOUT", "adafruit-pca9685", VPLUS, unit=2)
    )
    errors, _ = check(sub, catalog)
    assert has(errors, VPLUS, check="power_excess")


def test_twelve_servos_overload_one_rail(catalog: MemoryCatalog) -> None:
    errors, _ = check(rail_quad(1), catalog)
    overloaded = {e.message.split("'")[0].strip() for e in errors if e.check == "power_current"}
    assert overloaded == {"adafruit-pca9685", "pololu-d36v50f5 #1"}


def test_rail_in_use_needs_its_input_powered(catalog: MemoryCatalog) -> None:
    sub = rail_quad(1)
    sub["power_connections"] = [c for c in sub["power_connections"] if c["load_input"] != VPLUS]
    errors, _ = check(sub, catalog)
    assert has(errors, "which nothing feeds", check="power_missing")


def test_two_boards_with_one_feed_cant_power_both_rails(catalog: MemoryCatalog) -> None:
    sub = rail_quad(2)
    sub["power_connections"].pop(2)  # drop regulator #2 -> board V+
    errors, _ = check(sub, catalog)
    assert has(errors, "fed for 1 of 2 units")


def test_rail_voltage_comes_from_its_feed(catalog: MemoryCatalog) -> None:
    sub = rail_quad(1)
    sub["power_connections"][1] = power("lipo-2s-2200-25c", "Pack", "adafruit-pca9685", VPLUS)
    errors, _ = check(sub, catalog)
    # 8.4V on the 6V V+ input, and passed through to the 6V servos.
    too_high = [e.message for e in errors if "voltage too high" in e.message]
    assert any(VPLUS in m for m in too_high)
    assert any(RAIL in m and "6.4-8.4V" in m for m in too_high)


def test_unused_optional_rail_is_fine(catalog: MemoryCatalog) -> None:
    # The original quadruped powers servos straight from the regulators: V+ stays empty.
    errors, _ = check(quadruped(2), catalog)
    assert errors == []


# Notes about a servo driver's V+ rail, several of them verbatim from live evals where
# a phrase-matching check misread them and rejected correct designs. Notes aren't
# checked for rail routing: the power wiring the builder follows is generated from the
# verified power_connections, and the UI labels notes as unchecked.
RAIL_NOTES = [
    "Servo power comes from the two 5V bucks through the PCA9685's servo supply "
    "terminal block. Keep each buck's servo group on its own wiring.",
    "The PCA9685's V+ servo terminal is left unused because the servos are powered "
    "directly from the regulators.",
    "Leave the PCA9685's V+ terminal block unconnected.",
    "Nothing connects to the PCA9685 servo terminal; the servos get power elsewhere.",
    "The servos are not powered through the PCA9685's V+ rail.",
    "Do not connect anything to the PCA9685 V+ terminal.",
    "Servo power comes straight from the regulators, not the PCA9685 V+ terminal, so "
    "leave the PCA9685 V+ terminal block empty.",
    "The servos are powered from the bucks, not from the PCA9685 servo rail.",
    "Each MG996R has its own dedicated 5V UBEC, so the servos are not driven from the "
    "PCA9685 V+ rail",
    "Leave unused channels disconnected while powering servos through the PCA9685 V+ terminal.",
    "Each PCA9685 gets its own regulator on its V+ terminal block.",
    "Power the PCA9685 logic (VCC) from the Pico's 3.3V pin.",
]


@pytest.mark.parametrize("note", RAIL_NOTES)
def test_rail_notes_dont_reject_a_design(catalog: MemoryCatalog, note: str) -> None:
    # quadruped wires the servos straight to the regulators; rail_quad uses the rails.
    for sub in (quadruped(2), rail_quad(2)):
        sub["notes"] = [note]
        errors, _ = check(sub, catalog)
        assert errors == []


def test_rail_can_share_servos_with_a_direct_supply(catalog: MemoryCatalog) -> None:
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


def test_fed_by_must_name_an_input(catalog: MemoryCatalog) -> None:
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


def test_5v_logic_supply_on_a_3v3_bus_is_an_error(catalog: MemoryCatalog) -> None:
    errors, _ = check(pan_tilt(), catalog)
    (err,) = errors
    assert err.check == "logic_level"
    assert "adafruit-pca9685 (5V: its 'VCC (logic)' is fed 5.25V)" in err.message
    assert "Power adafruit-pca9685's 'VCC (logic)' from 3.3V" in err.message


def test_3v3_logic_supply_on_a_3v3_bus_passes(catalog: MemoryCatalog) -> None:
    # Same design, servo rail unchanged, VCC moved to the Pi's 3.3V pin.
    errors, warnings = check(pan_tilt(("raspberry-pi-zero-2-w", "3.3V pin")), catalog)
    assert errors == []
    assert "logic_level" not in checks(warnings)


def test_5v_logic_supply_with_a_5v_controller_passes(catalog: MemoryCatalog) -> None:
    sub = pan_tilt()
    sub["bom_lines"][0] = line("arduino-uno-r3")
    sub["power_connections"][0] = power(
        "usb-c-5v-3a-psu", "USB-C 5V", "arduino-uno-r3", "USB / 5V pin (regulated)"
    )
    sub["signal_connections"][0] = signal("arduino-uno-r3", "adafruit-pca9685", "i2c")
    errors, warnings = check(sub, catalog)
    assert errors == []
    assert "logic_level" not in checks(warnings)


def test_one_board_of_two_on_5v_logic_supply_is_an_error(catalog: MemoryCatalog) -> None:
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


def test_logic_supply_must_name_an_input(catalog: MemoryCatalog) -> None:
    pca = catalog.get("adafruit-pca9685")
    assert pca is not None
    with pytest.raises(ValueError, match="logic_supply names unknown input"):
        pca.specs.model_validate({**pca.specs.model_dump(), "logic_supply": "VDD"})


def test_i2c_shifting_needs_two_channels_per_bus(catalog: MemoryCatalog) -> None:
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
    assert has(warnings, "route these signals through the level shifter")

    one_channel = with_specs(
        catalog,
        "sparkfun-logic-level-converter",
        interfaces_provided=[Interface(type=InterfaceType.LEVEL_SHIFT, count=1)],
    )
    errors, _ = check(sub, one_channel)
    assert has(errors, "2 signal lines need level shifting")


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


def test_duplicate_signal_rows_merge_into_one(catalog: MemoryCatalog) -> None:
    # Verbatim rows from the live eval: each link listed twice, once per unit.
    sub = four_wd(
        [
            signal("raspberry-pi-pico", "adafruit-drv8833", "pwm", 1),
            signal("raspberry-pi-pico", "adafruit-drv8833", "pwm", 1),
            signal("adafruit-drv8833", "adafruit-tt-motor-200rpm", "dc_motor", 2),
            signal("adafruit-drv8833", "adafruit-tt-motor-200rpm", "dc_motor", 2),
        ]
    )
    design = priced(sub, catalog)
    assert [(c.provider, c.consumer, c.quantity) for c in design.signal_connections] == [
        ("raspberry-pi-pico", "adafruit-drv8833", 2),
        ("adafruit-drv8833", "adafruit-tt-motor-200rpm", 4),
    ]
    errors, warnings = check(sub, catalog)
    assert errors == []
    messages = [w.message for w in warnings]
    assert len(messages) == len(set(messages))


def test_partial_duplicate_rows_sum(catalog: MemoryCatalog) -> None:
    sub = quadruped(2)
    sub["signal_connections"] = [
        c for c in sub["signal_connections"] if c["consumer"] != "towerpro-mg90s"
    ] + [signal("adafruit-pca9685", "towerpro-mg90s", "pwm", 5)] * 2
    design = priced(sub, catalog)
    (servo_row,) = [c for c in design.signal_connections if c.consumer == "towerpro-mg90s"]
    assert servo_row.quantity == 10
    errors, _ = check(sub, catalog)
    assert has(errors, "2 of 12 towerpro-mg90s have no pwm")


def test_repeated_all_units_row_counts_once(catalog: MemoryCatalog) -> None:
    sub = quadruped(2)
    sub["signal_connections"].append(dict(sub["signal_connections"][-1]))
    before = len(quadruped(2)["signal_connections"])
    assert len(priced(sub, catalog).signal_connections) == before
    errors, _ = check(sub, catalog)
    assert errors == []


def test_merged_rows_serving_more_units_than_the_bom_is_an_error(catalog: MemoryCatalog) -> None:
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


def test_units_served_by_several_providers_more_than_once_is_an_error(
    catalog: MemoryCatalog,
) -> None:
    # 12 servos on the PCA9685 plus one more assignment straight from the Pico.
    sub = quadruped(2)
    sub["signal_connections"].append(signal("raspberry-pi-pico", "towerpro-mg90s", "pwm", 1))
    errors, _ = check(sub, catalog)
    assert has(errors, "give pwm to 13 towerpro-mg90s but the BOM has 12")


def test_load_well_under_an_estimated_limit_gets_only_the_estimate_note(
    catalog: MemoryCatalog,
) -> None:
    # Two SG90s on the rail peak at 1.3A, 26% of the estimate.
    errors, warnings = check(pan_tilt(("raspberry-pi-zero-2-w", "3.3V pin")), catalog)
    assert errors == []
    current = [w.message for w in warnings if w.check == "power_current"]
    assert f"adafruit-pca9685 '{RAIL}' is checked against an estimated 5.00A limit" in " ".join(
        current
    )
    assert not any("little margin" in m for m in current)


def test_load_at_an_estimated_limit_passes_with_a_margin_warning(catalog: MemoryCatalog) -> None:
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
    assert has(warnings, expected)


# ---- misnamed connections ----------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "conn", "message"),
    [
        # Live eval e70049: a regulator wired to 'IN+' (an LM2596 name) instead of 'VIN'.
        (
            0,
            power("lipo-2s-2200-25c", "Pack", "pololu-d24v22f5", "IN+"),
            "pololu-d24v22f5 has no power input 'IN+'; its inputs are ['VIN']",
        ),
        (
            1,
            power("pololu-d24v22f5", "5V OUT", "raspberry-pi-pico", "VSYS pin"),
            "pololu-d24v22f5 has no power output '5V OUT'; its outputs are ['VOUT']",
        ),
    ],
    ids=["input", "output"],
)
def test_misnamed_connection_is_one_error(
    catalog: MemoryCatalog, row: int, conn: dict[str, Any], message: str
) -> None:
    sub = lipo_car()
    sub["power_connections"][row] = conn
    errors, _ = check(sub, catalog)
    wiring = [e.message for e in errors if e.check in ("power_wiring", "power_missing")]
    assert wiring == [message]


def test_misnamed_rail_feed_is_one_error(catalog: MemoryCatalog) -> None:
    sub = rail_quad(2)
    assert sub["power_connections"][1]["load_input"] == VPLUS
    sub["power_connections"][1] = power(
        "pololu-d36v50f5", "VOUT", "adafruit-pca9685", "V+", 1, unit=1
    )
    errors, _ = check(sub, catalog)
    assert [e.check for e in errors] == ["power_wiring"]


def test_misnamed_input_still_leaves_other_parts_unpowered(catalog: MemoryCatalog) -> None:
    # The typo excuses only the part it was aimed at.
    sub = lipo_car()
    sub["power_connections"][0] = power("lipo-2s-2200-25c", "Pack", "pololu-d24v22f5", "IN+")
    sub["power_connections"].pop(2)  # the DRV8833 motor supply, really missing
    errors, _ = check(sub, catalog)
    assert has(errors, "adafruit-drv8833 have no power connection")
    assert not has(errors, "pololu-d24v22f5 have no power connection")
