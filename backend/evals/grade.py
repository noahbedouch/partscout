"""Deterministic grading. No model calls: every check reads the design and the catalog.

A case passes when every check that applies to it passes:
- outcome: a design came back iff the case expects one. For no_design cases, only a
  real give-up counts (repeated rejections or the iteration cap); a refusal or a
  truncated response isn't the agent correctly finding the request impossible.
- parts_exist: every BOM part id is in the catalog (the tools should make this
  impossible to fail; the check guards against that changing).
- verified: re-running the verifier on the returned design finds no errors. This is
  independent of the agent loop's own check, so it catches a design that slipped past.
- budget: the BOM total, recomputed here from catalog prices, is within the case's
  budget when it has one.
- requirements: each case requirement is met (see cases.Requirement).
"""

from dataclasses import dataclass, field

from app.catalog import Catalog
from app.models import Design
from app.verify import verify_design
from evals.cases import Case, Requirement


@dataclass
class Grade:
    checks: dict[str, bool]
    details: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(self.checks.values())

    def scores(self) -> dict[str, float]:
        """Numeric form for results.jsonl: 1.0 pass, 0.0 fail, plus the overall pass."""
        return {"pass": float(self.passed), **{k: float(v) for k, v in self.checks.items()}}


def _units(design: Design, catalog: Catalog, req: Requirement) -> int:
    total = 0
    for line in design.bom_lines:
        part = catalog.get(line.part_id)
        if part is None:
            continue
        if line.part_id in req.parts or (
            req.category is not None and part.category == req.category
        ):
            total += line.quantity
    return total


GIVE_UPS = {"stalled", "iteration_cap"}


def grade(
    case: Case, design: Design | None, catalog: Catalog, failure_kind: str | None = None
) -> Grade:
    if design is None:
        if case.expect == "design":
            return Grade(
                checks={"outcome": False},
                details=["no design came back, but the case is solvable"],
            )
        ok = failure_kind in GIVE_UPS
        return Grade(
            checks={"outcome": ok},
            details=[] if ok else [f"no design, but the run ended by {failure_kind}"],
        )
    if case.expect == "no_design":
        return Grade(
            checks={"outcome": False},
            details=["a design came back for a request the catalog can't satisfy"],
        )

    checks: dict[str, bool] = {"outcome": True}
    details: list[str] = []

    # Recomputed from catalog prices rather than read from the design, so a wrong
    # total can't hide cost from either the verifier's budget check or ours.
    total = round(
        sum(
            part.price_usd * b.quantity
            for b in design.bom_lines
            if (part := catalog.get(b.part_id)) is not None
        ),
        2,
    )
    if abs(total - design.total_cost_usd) > 0.005:
        details.append(f"design says ${design.total_cost_usd:.2f} but its parts cost ${total:.2f}")

    unknown = sorted({b.part_id for b in design.bom_lines if catalog.get(b.part_id) is None})
    checks["parts_exist"] = not unknown
    if unknown:
        details.append(f"unknown part ids: {', '.join(unknown)}")
        # The verifier assumes catalog parts, so it can't run on this design.
        checks["verified"] = False
    else:
        recosted = design.model_copy(update={"total_cost_usd": total})
        issues = verify_design(recosted, catalog, case.effective_budget)
        errors = [i for i in issues if i.severity == "error"]
        checks["verified"] = not errors
        details.extend(f"[{i.check}] {i.message}" for i in errors)

    budget = case.effective_budget
    if budget is not None:
        checks["budget"] = total <= budget + 1e-9
        if not checks["budget"]:
            details.append(f"total ${total:.2f} is over the ${budget:.2f} budget")

    missing = []
    for req in case.requirements:
        got = _units(design, catalog, req)
        if got < req.min_qty:
            missing.append(f"{req.label} (have {got}, need {req.min_qty})")
    if case.requirements:
        checks["requirements"] = not missing
        details.extend(f"missing requirement: {m}" for m in missing)

    return Grade(checks=checks, details=details)
