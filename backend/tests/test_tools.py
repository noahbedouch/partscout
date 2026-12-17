import json
from pathlib import Path
from typing import Any

import pytest

from app.catalog import Catalog
from app.tools import (
    CHECK_POWER,
    GET_PART,
    REPORT_INFEASIBLE,
    SEARCH_PARTS,
    SUBMIT_DESIGN,
    TOOLS,
    execute_tool,
    supply_line,
)
from tests.designs import quadruped, robot_car

PROJECT = "a small robot car"


def run(name: str, tool_input: dict[str, Any], catalog: Catalog) -> Any:
    return execute_tool(name, tool_input, catalog, project=PROJECT)


def valid_submission() -> dict[str, Any]:
    return robot_car()


def test_tool_definitions_are_well_formed() -> None:
    names = [t["name"] for t in TOOLS]
    assert names == [SEARCH_PARTS, GET_PART, CHECK_POWER, SUBMIT_DESIGN, REPORT_INFEASIBLE]
    for tool in TOOLS:
        assert tool["description"]
        assert tool["input_schema"]["type"] == "object"


def test_search_returns_summaries(catalog: Catalog) -> None:
    out = run(SEARCH_PARTS, {"category": "servo", "limit": 2}, catalog)
    assert not out.is_error
    results = json.loads(out.content)
    assert len(results) == 2
    assert {"id", "price_usd", "power_inputs", "requires"} <= results[0].keys()
    assert "url" not in results[0]


def test_search_with_no_matches_says_so(catalog: Catalog) -> None:
    out = run(SEARCH_PARTS, {"query": "flux capacitor"}, catalog)
    assert not out.is_error
    assert "No parts matched" in out.content


def test_search_bad_input_is_an_error_the_model_can_read(catalog: Catalog) -> None:
    out = run(SEARCH_PARTS, {"category": "spaceship"}, catalog)
    assert out.is_error
    assert "category" in out.content


def test_get_part(catalog: Catalog) -> None:
    out = run(GET_PART, {"part_id": "hc-sr04"}, catalog)
    assert not out.is_error
    assert json.loads(out.content)["url"].startswith("https://")
    missing = run(GET_PART, {"part_id": "nope"}, catalog)
    assert missing.is_error


def test_submit_valid_design_computes_total(catalog: Catalog) -> None:
    out = run(SUBMIT_DESIGN, valid_submission(), catalog)
    assert not out.is_error
    assert out.design is not None
    assert out.design.project == PROJECT
    assert out.design.total_cost_usd == round(4.0 + 4.95 + 2 * 2.95 + 5.0, 2)
    assert out.verified
    assert {w.check for w in out.design.warnings} == {"voltage", "motor_voltage"}


def test_submit_rejects_unknown_parts_and_subsystems(catalog: Catalog) -> None:
    sub = valid_submission()
    sub["bom_lines"][0]["part_id"] = "made-up-part"
    sub["bom_lines"][1]["subsystem"] = "nonexistent"
    out = run(SUBMIT_DESIGN, sub, catalog)
    assert out.is_error and out.design is None
    assert "made-up-part" in out.content
    assert "nonexistent" in out.content


def test_submit_rejects_duplicate_lines(catalog: Catalog) -> None:
    sub = valid_submission()
    sub["bom_lines"].append(dict(sub["bom_lines"][0]))
    out = run(SUBMIT_DESIGN, sub, catalog)
    assert out.is_error
    assert "more than one" in out.content


def test_unknown_tool(catalog: Catalog) -> None:
    assert run("launch_rocket", {}, catalog).is_error


def test_submit_failing_verification_is_sent_back(catalog: Catalog) -> None:
    out = run(SUBMIT_DESIGN, quadruped(regulators=1), catalog)
    assert out.is_error and out.verified and out.design is None
    assert "failed verification" in out.content
    assert "[power_current]" in out.content


def test_submit_checks_budget(catalog: Catalog) -> None:
    out = execute_tool(
        SUBMIT_DESIGN, quadruped(regulators=2), catalog, project=PROJECT, budget_usd=100
    )
    assert out.is_error
    assert "[budget]" in out.content


def test_search_summary_shows_power_input_rule(catalog: Catalog) -> None:
    out = run(SEARCH_PARTS, {"query": "pico", "category": "microcontroller", "limit": 1}, catalog)
    pico = json.loads(out.content)[0]
    assert pico["power_inputs_needed"] == "any one"
    assert pico["power_inputs"][0] == {"name": "VSYS pin", "min_v": 1.8, "max_v": 5.5}


# ---- report_infeasible ------------------------------------------------------------


def infeasible(tool_input: dict[str, Any], catalog: Catalog, budget: float | None = 60) -> Any:
    return execute_tool(REPORT_INFEASIBLE, tool_input, catalog, project=PROJECT, budget_usd=budget)


def over_budget(*parts: tuple[str, int]) -> dict[str, Any]:
    return {
        "reason": "over_budget",
        "explanation": "Twelve MG996R servos alone cost more than the budget.",
        "minimum_parts": [{"part_id": p, "quantity": q} for p, q in parts],
    }


def test_over_budget_report_is_checked_and_accepted(catalog: Catalog) -> None:
    out = infeasible(over_budget(("towerpro-mg996r", 12)), catalog)
    assert not out.is_error
    assert out.infeasible.minimum_cost_usd == 120.0
    assert out.infeasible.budget_usd == 60


def test_over_budget_report_within_budget_is_rejected(catalog: Catalog) -> None:
    out = infeasible(over_budget(("towerpro-sg90", 12)), catalog)  # $36
    assert out.is_error and out.infeasible is None
    assert "within the $60.00 budget" in out.content


def test_over_budget_report_needs_a_budget_and_real_parts(catalog: Catalog) -> None:
    assert infeasible(over_budget(("towerpro-mg996r", 12)), catalog, budget=None).is_error
    assert infeasible(over_budget(("flux-capacitor", 1)), catalog).is_error
    assert infeasible(over_budget(), catalog).is_error
    dup = over_budget(("towerpro-mg996r", 6), ("towerpro-mg996r", 6))
    assert infeasible(dup, catalog).is_error


def test_not_in_catalog_report(catalog: Catalog) -> None:
    report = {
        "reason": "not_in_catalog",
        "explanation": "There are no brushless motors.",
        "missing": ["brushless motor"],
    }
    out = infeasible(report, catalog)
    assert not out.is_error and out.infeasible.missing == ["brushless motor"]


def test_not_in_catalog_report_is_rejected_when_search_finds_it(catalog: Catalog) -> None:
    for missing in ["raspberry-pi-pico", "servo"]:
        report = {"reason": "not_in_catalog", "explanation": "x", "missing": [missing]}
        out = infeasible(report, catalog)
        assert out.is_error and "the catalog has parts matching" in out.content


def test_accepted_design_gets_generated_power_steps(catalog: Catalog) -> None:
    out = run(SUBMIT_DESIGN, valid_submission(), catalog)
    assert out.design is not None
    (cell,) = out.design.power_steps
    assert cell.source == "samsung-18650-25r" and cell.voltage == "2.5-4.2V"
    assert {ld.part_id for ld in cell.loads} == {"raspberry-pi-pico", "adafruit-drv8833"}


def test_submit_accepts_lists_sent_as_json_strings(catalog: Catalog) -> None:
    # Live eval c1ac5c: Haiku sent power_connections as a JSON-encoded string.
    sub = valid_submission()
    expected = run(SUBMIT_DESIGN, valid_submission(), catalog)
    sub["power_connections"] = json.dumps(sub["power_connections"])
    sub["notes"] = json.dumps(["Charge the cell before first use."])
    out = run(SUBMIT_DESIGN, sub, catalog)
    assert not out.is_error
    assert out.design is not None and expected.design is not None
    assert out.design.power_connections == expected.design.power_connections
    assert out.design.notes == ["Charge the cell before first use."]


def test_submit_recovers_fields_spilled_into_a_list_string(catalog: Catalog) -> None:
    # Live eval c1ac5c, verbatim shape: power_connections held its list followed by
    # the signal_connections and notes, and those keys were missing from the input.
    sub = valid_submission()
    expected = run(SUBMIT_DESIGN, valid_submission(), catalog)
    pc, sc = sub.pop("power_connections"), sub.pop("signal_connections")
    sub.pop("notes", None)
    notes = ["Charge the cell before first use."]
    sub["power_connections"] = (
        f'{json.dumps(pc)}, "signal_connections": {json.dumps(sc)}, "notes": {json.dumps(notes)}'
    )
    out = run(SUBMIT_DESIGN, sub, catalog)
    assert not out.is_error
    assert out.design is not None and expected.design is not None
    assert out.design.power_connections == expected.design.power_connections
    assert out.design.signal_connections == expected.design.signal_connections
    assert out.design.notes == notes


def test_spill_that_would_overwrite_a_field_is_rejected(catalog: Catalog) -> None:
    sub = valid_submission()
    sub["power_connections"] = f'{json.dumps(sub["power_connections"])}, "bom_lines": []'
    out = run(SUBMIT_DESIGN, sub, catalog)
    assert out.is_error
    assert "power_connections" in out.content


def test_submit_still_rejects_strings_that_arent_json_lists(catalog: Catalog) -> None:
    for bad in ("connect the battery to everything", '{"source": "x"}'):
        sub = valid_submission()
        sub["power_connections"] = bad
        out = run(SUBMIT_DESIGN, sub, catalog)
        assert out.is_error
        assert "power_connections" in out.content


def test_infeasible_report_accepts_lists_sent_as_json_strings(catalog: Catalog) -> None:
    report = over_budget(("towerpro-mg996r", 12))
    report["minimum_parts"] = json.dumps(report["minimum_parts"])
    out = infeasible(report, catalog)
    assert not out.is_error
    assert out.infeasible.minimum_cost_usd == 120.0


def draft(submission: dict[str, Any]) -> dict[str, Any]:
    """The check_power input for a submission: parts, power wiring, and settings."""
    return {
        "bom_lines": [
            {"part_id": ln["part_id"], "quantity": ln["quantity"]} for ln in submission["bom_lines"]
        ],
        "power_connections": submission["power_connections"],
        "output_settings": submission.get("output_settings", []),
        "signal_connections": submission.get("signal_connections", []),
    }


def test_check_power_reports_overload_and_supply_loads(catalog: Catalog) -> None:
    out = run(CHECK_POWER, draft(quadruped(regulators=1)), catalog)
    # A dry run: the tool worked, so it's not an error, and nothing is final.
    assert not out.is_error and out.design is None and not out.verified
    assert "Power check: 1 error" in out.content
    assert "[power_current]" in out.content
    # The same overload submit_design rejects, with the load table to fix it from.
    assert "pololu-d36v50f5 'VOUT' at 5V: 8.55A / 5.50A (155%)" in out.content
    assert "12x towerpro-mg90s 'V+'" in out.content


def test_check_power_on_good_wiring_has_no_errors(catalog: Catalog) -> None:
    out = run(CHECK_POWER, draft(quadruped(regulators=2)), catalog)
    assert "Power check: 0 errors" in out.content
    assert "Errors" not in out.content
    assert "pololu-d36v50f5 #1 'VOUT'" in out.content
    assert "pololu-d36v50f5 #2 'VOUT'" in out.content


def test_check_power_matches_the_verifier(catalog: Catalog) -> None:
    """Every power error submit_design reports, the dry run reports too."""
    sub = quadruped(regulators=2, assign_units=False)
    submitted = run(SUBMIT_DESIGN, sub, catalog).content
    checked = run(CHECK_POWER, draft(sub), catalog).content
    power_errors = [
        ln for ln in submitted.splitlines() if ln.startswith(("- [power", "- [voltage"))
    ]
    assert power_errors
    for ln in power_errors:
        assert ln in checked


def test_check_power_rejects_unknown_parts(catalog: Catalog) -> None:
    sub = draft(robot_car())
    sub["bom_lines"].append({"part_id": "flux-capacitor", "quantity": 1})
    out = run(CHECK_POWER, sub, catalog)
    assert out.is_error and "flux-capacitor" in out.content


def test_check_power_flags_unset_adjustable_output(catalog: Catalog) -> None:
    sub = draft(robot_car())
    sub["bom_lines"] += [{"part_id": "lm2596-buck-module", "quantity": 1}]
    sub["power_connections"] = [
        c for c in sub["power_connections"] if c["load"] != "raspberry-pi-pico"
    ] + [
        {
            "source": "samsung-18650-25r",
            "source_output": "Cell",
            "load": "lm2596-buck-module",
            "load_input": "IN+",
        },
        {
            "source": "lm2596-buck-module",
            "source_output": "OUT+ (adjustable)",
            "load": "raspberry-pi-pico",
            "load_input": "VSYS pin",
        },
    ]
    out = run(CHECK_POWER, sub, catalog)
    assert "[output_setting]" in out.content
    assert "lm2596-buck-module 'OUT+ (adjustable)' at not set" in out.content


REFERENCES = Path(__file__).resolve().parents[2] / "evals" / "references"


@pytest.mark.parametrize(
    "path",
    sorted(p for p in REFERENCES.glob("*.json") if not p.name.endswith(".infeasible.json")),
    ids=lambda p: p.stem,
)
def test_check_power_agrees_with_submit_on_reference_designs(path: Path, catalog: Catalog) -> None:
    """Every eval reference design passes submit_design. The dry run must find no power
    errors in it and report exactly the supply loads the accepted design's wiring
    instructions show (motors included)."""
    reference = json.loads(path.read_text(encoding="utf-8"))
    accepted = run(SUBMIT_DESIGN, reference, catalog)
    assert accepted.design is not None, accepted.content
    checked = run(CHECK_POWER, draft(reference), catalog).content
    assert "Power check: 0 errors" in checked
    for step in accepted.design.power_steps:
        assert supply_line(step) in checked


def test_check_power_counts_motor_current(catalog: Catalog) -> None:
    out = run(CHECK_POWER, draft(robot_car()), catalog)
    # Two stalled TT motors through the DRV8833, plus the Pico, on the one cell.
    assert "- samsung-18650-25r 'Cell' at 2.5-4.2V: 2.10A / 20.00A" in out.content


def test_check_power_flags_motors_without_a_driver_link(catalog: Catalog) -> None:
    sub = draft(robot_car())
    sub["signal_connections"] = []
    out = run(CHECK_POWER, sub, catalog)
    assert "Power check: 1 error" in out.content
    assert "[motor_link] 2 of 2 adafruit-tt-motor-200rpm have no driver link" in out.content


def test_check_power_ignores_motor_links_from_non_drivers(catalog: Catalog) -> None:
    """A dc_motor link from the battery adds no motor current, so it isn't coverage."""
    sub = draft(robot_car())
    for s in sub["signal_connections"]:
        if s["interface"] == "dc_motor":
            s["provider"] = "samsung-18650-25r"
    out = run(CHECK_POWER, sub, catalog)
    assert "[motor_link] 2 of 2 adafruit-tt-motor-200rpm have no driver link" in out.content


def test_check_power_catches_motor_overvoltage(catalog: Catalog) -> None:
    """A 2S pack on the DRV8833's motor supply puts up to 8.4V on 3-6V TT motors."""
    sub = draft(robot_car())
    sub["bom_lines"].append({"part_id": "lipo-2s-2200-25c", "quantity": 1})
    for c in sub["power_connections"]:
        if c["load"] == "adafruit-drv8833":
            c["source"], c["source_output"] = "lipo-2s-2200-25c", "Pack"
    out = run(CHECK_POWER, sub, catalog)
    assert "[motor_voltage] voltage too high: adafruit-tt-motor-200rpm" in out.content
