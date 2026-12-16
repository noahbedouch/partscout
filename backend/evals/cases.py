"""Eval case definitions, loaded from evals/cases.json at the repo root."""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.config import REPO_ROOT
from app.models import Category
from app.tools import REPORT_INFEASIBLE, SUBMIT_DESIGN
from app.verify import infer_budget

EVALS_DIR = REPO_ROOT / "evals"
CASES_PATH = EVALS_DIR / "cases.json"
REFERENCES_DIR = EVALS_DIR / "references"


class Requirement(BaseModel):
    """The BOM must hold at least min_qty units from a category or from a list of parts."""

    label: str
    category: Category | None = None
    parts: list[str] = []
    min_qty: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _one_target(self) -> "Requirement":
        if (self.category is None) == (not self.parts):
            raise ValueError(f"requirement {self.label!r} needs exactly one of category or parts")
        return self


class Case(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    tags: list[str] = []
    prompt: str = Field(min_length=10, max_length=2000)
    budget_usd: float | None = Field(default=None, gt=0)
    expect: Literal["design", "no_design"]
    # no_design only: the report_infeasible reason a correct answer gives.
    reason: Literal["over_budget", "not_in_catalog"] | None = None
    requirements: list[Requirement] = []
    # not_in_catalog only: words, one of which the report's `missing` list must contain,
    # so the agent is reporting the right absence (the buzzer, not the Arduino).
    missing_any: list[str] = []

    @model_validator(mode="after")
    def _reason_matches_expect(self) -> "Case":
        if (self.reason is not None) != (self.expect == "no_design"):
            raise ValueError(f"case {self.id}: give a reason exactly when expect is no_design")
        if bool(self.missing_any) != (self.reason == "not_in_catalog"):
            raise ValueError(f"case {self.id}: give missing_any exactly for not_in_catalog")
        return self

    @property
    def effective_budget(self) -> float | None:
        """The budget the agent works to: same rule as app.agent.run_design."""
        return self.budget_usd or infer_budget(self.prompt)


def load_cases(path: Path = CASES_PATH) -> list[Case]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    cases = [Case.model_validate(c) for c in raw["cases"]]
    ids = [c.id for c in cases]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"duplicate case ids: {sorted(dupes)}")
    return cases


def load_reference(
    case_id: str, directory: Path = REFERENCES_DIR
) -> tuple[str, dict[str, Any]] | None:
    """The correct final tool call for a case, as (tool name, input): a hand-built
    submit_design that passes verification (<id>.json), or a report_infeasible whose
    evidence holds (<id>.infeasible.json)."""
    for suffix, tool in ((".json", SUBMIT_DESIGN), (".infeasible.json", REPORT_INFEASIBLE)):
        path = directory / f"{case_id}{suffix}"
        if path.exists():
            data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            return tool, data
    return None
