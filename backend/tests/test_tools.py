import json
from typing import Any

from app.catalog import Catalog
from app.tools import GET_PART, SEARCH_PARTS, SUBMIT_DESIGN, TOOLS, execute_tool

PROJECT = "a small robot car"


def run(name: str, tool_input: dict[str, Any], catalog: Catalog) -> Any:
    return execute_tool(name, tool_input, catalog, project=PROJECT)


def valid_submission() -> dict[str, Any]:
    return {
        "subsystems": [
            {"name": "control", "purpose": "brain"},
            {"name": "drive", "purpose": "wheels"},
        ],
        "bom_lines": [
            {"part_id": "raspberry-pi-pico", "quantity": 1, "subsystem": "control", "reason": "x"},
            {
                "part_id": "adafruit-tt-motor-200rpm",
                "quantity": 2,
                "subsystem": "drive",
                "reason": "y",
            },
        ],
        "notes": ["power motors separately"],
    }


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
    assert out.design.total_cost_usd == round(4.0 + 2 * 2.95, 2)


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
