"""Final answers the verifier sent back in past live evals, replayed offline.

Each file in evals/regressions/ is one rejected submission, verbatim. "accept" ones were
false positives the verifier has since stopped raising; "reject" ones were real
mistakes it must keep catching, with the same checks. A change that flips either kind
shows up here instead of in a paid live run.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from app.catalog import Catalog
from app.tools import execute_tool
from evals.cases import EVALS_DIR
from evals.traces import ISSUE_LINE

REGRESSIONS = sorted((EVALS_DIR / "regressions").glob("*.json"))


def test_there_are_regressions() -> None:
    assert len(REGRESSIONS) >= 20


@pytest.mark.parametrize("path", REGRESSIONS, ids=[p.stem for p in REGRESSIONS])
def test_past_rejection(catalog: Catalog, path: Path) -> None:
    rec: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    outcome = execute_tool(
        rec["tool"], rec["input"], catalog, project=rec["prompt"], budget_usd=rec["budget_usd"]
    )
    accepted = outcome.design is not None or outcome.infeasible is not None
    if rec["expect"] == "accept":
        assert accepted, outcome.content
        return
    assert not accepted
    checks = sorted({c for c, _ in ISSUE_LINE.findall(outcome.content)}) or ["invalid_input"]
    assert checks == rec["checks"], outcome.content
