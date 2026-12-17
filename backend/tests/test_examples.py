"""The demo's saved examples (frontend/src/examples.json) still hold under the current code."""

import json

import pytest

from app.catalog import Catalog
from app.models import DesignResult
from app.verify import verify_design
from evals.examples import OUT_PATH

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
    bundled = {p["id"] for p in DATA["parts"]}
    for example in DATA["examples"]:
        result = DesignResult.model_validate(example["result"])
        used = (
            {b.part_id for b in result.design.bom_lines}
            if result.design
            else {p.part_id for p in result.infeasible.minimum_parts}  # type: ignore[union-attr]
        )
        assert used <= bundled
