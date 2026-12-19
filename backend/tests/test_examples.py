"""The demo's saved examples (frontend/src/examples.json) still hold under the current code."""

import json
from pathlib import Path

import pytest

from app.catalog import Catalog
from app.models import DesignResult
from app.verify import verify_design
from evals import examples
from evals.cases import load_cases, load_reference
from evals.clients import Ledger
from evals.examples import OUT_PATH
from evals.run import run_suite
from tests.fakes import FakeClient, FakeResponse, tool_call

DATA = json.loads(OUT_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize("example", DATA["examples"], ids=[e["id"] for e in DATA["examples"]])
def test_saved_example_still_verifies(catalog: Catalog, example: dict[str, object]) -> None:
    result = DesignResult.model_validate(example["result"])
    if result.design is not None:
        errors = [
            i
            for i in verify_design(result.design, catalog, result.design.budget_usd)
            if i.severity == "error"
        ]
        assert errors == []
    else:
        assert result.infeasible is not None
        for pq in result.infeasible.minimum_parts:
            assert catalog.get(pq.part_id) is not None


def test_saved_examples_bundle_their_parts(catalog: Catalog) -> None:
    # Worked out here rather than with examples.parts_used, so a bug in that helper
    # can't leave parts out of the bundle and out of this check together.
    bundled = {p["id"] for p in DATA["parts"]}
    for example in DATA["examples"]:
        result = DesignResult.model_validate(example["result"])
        if result.design is not None:
            shown = {b.part_id for b in result.design.bom_lines}
        else:
            assert result.infeasible is not None
            shown = {p.part_id for p in result.infeasible.minimum_parts}
        assert shown <= bundled


@pytest.mark.parametrize("design_first", [True, False], ids=["design-first", "report-first"])
def test_build_keeps_the_last_accepted_answer(
    catalog: Catalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, design_first: bool
) -> None:
    # A last turn with an accepted design and an accepted report: unlike the agent and
    # evals.replay, build keeps whichever came last.
    case = next(c for c in load_cases() if c.id == "robot-car-basic")
    design, report = load_reference(case.id), load_reference("oled-desk-clock")
    assert design is not None and report is not None
    calls = [design, report] if design_first else [report, design]
    client = FakeClient([FakeResponse([tool_call(*calls[0], "a"), tool_call(*calls[1], "b")])])
    run_suite(
        [case],
        catalog,
        lambda c: client,
        model="test",
        ledger=Ledger((0, 0)),
        out_dir=tmp_path,
        echo=lambda _: None,
    )
    monkeypatch.setattr(examples, "EXAMPLES", [(case.id, "Robot car")])
    (example,) = examples.build(tmp_path, catalog)["examples"]
    result = DesignResult.model_validate(example["result"])
    if design_first:
        assert result.design is None and result.infeasible is not None
    else:
        assert result.design is not None and result.infeasible is None
