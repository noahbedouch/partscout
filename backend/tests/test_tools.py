import json
from typing import Any

from app.catalog import Catalog
from app.tools import GET_PART, SEARCH_PARTS, SUBMIT_DESIGN, TOOLS, execute_tool
from tests.designs import quadruped, robot_car

PROJECT = "a small robot car"


def run(name: str, tool_input: dict[str, Any], catalog: Catalog) -> Any:
    return execute_tool(name, tool_input, catalog, project=PROJECT)


def valid_submission() -> dict[str, Any]:
    return robot_car()


def test_tool_definitions_are_well_formed() -> None:
    names = [t["name"] for t in TOOLS]
    assert names == [SEARCH_PARTS, GET_PART, SUBMIT_DESIGN]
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
