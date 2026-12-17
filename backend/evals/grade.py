"""Deterministic grading. No model calls: every check reads the design and the catalog.

A case passes when every check that applies to it passes:
- outcome: solvable cases need a design; no_design cases need an accepted
  report_infeasible. Giving up any other way (repeated rejections, the iteration cap,
  a refusal) fails: the user gets no explanation.
- reason / evidence (no_design): the report gives the case's reason, and for
  over_budget the requested parts in its minimum_parts, counted only up to the
  requested quantities, cost more than the budget. Any such subset proves the whole
  request impossible, so the report needn't list every requirement; padding the list
  with optional parts or inflated counts adds nothing.
  For not_in_catalog, the report's missing list names one of the case's missing_any
  words, so it reports the right absence.
- parts_exist: every BOM part id is in the catalog (the tools should make this
  impossible to fail; the check guards against that changing).
- verified: re-running the verifier on the returned design finds no errors. This is
  independent of the agent loop's own check, so it catches a design that slipped past.
- budget: the BOM total, recomputed here from catalog prices, is within the case's
  budget when it has one. Only catalog parts count: things the notes say to buy
  elsewhere (wire, chassis, chargers) have no price, so the real build costs more.
- requirements: each case requirement is met (see cases.Requirement).
"""

from dataclasses import dataclass, field

from app.catalog import Catalog
from app.models import Design, Infeasibility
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


Lines = list[tuple[str, int]]  # (part id, quantity)


def _matching(lines: Lines, catalog: Catalog, req: Requirement) -> list[tuple[float, int]]:
    """(unit price, quantity) of the lines that count toward a requirement."""
    out = []
    for pid, qty in lines:
        part = catalog.get(pid)
        if part is None:
            continue
        if pid in req.parts or (req.category is not None and part.category == req.category):
            out.append((part.price_usd, qty))
    return out


def _units(lines: Lines, catalog: Catalog, req: Requirement) -> int:
    return sum(q for _, q in _matching(lines, catalog, req))


def _missing(case: Case, lines: Lines, catalog: Catalog) -> list[str]:
    missing = []
    for req in case.requirements:
        got = _units(lines, catalog, req)
        if got < req.min_qty:
            missing.append(f"{req.label} (have {got}, need {req.min_qty})")
    return missing


def _requested_cost(case: Case, lines: Lines, catalog: Catalog) -> float:
    """What the requested parts alone cost: per requirement, the cheapest matching units
    up to min_qty. Extra parts and inflated quantities add nothing."""
    total = 0.0
    for req in case.requirements:
        need = req.min_qty
        for price, qty in sorted(_matching(lines, catalog, req)):
            take = min(qty, need)
            total += price * take
            need -= take
            if need == 0:
                break
    return round(total, 2)


def _grade_report(case: Case, report: Infeasibility, catalog: Catalog) -> Grade:
    checks: dict[str, bool] = {"outcome": True, "reason": report.reason == case.reason}
    details: list[str] = []
    if not checks["reason"]:
        details.append(f"reported {report.reason}, but the case is {case.reason}")
    if report.reason == "over_budget":
        lines = [(pq.part_id, pq.quantity) for pq in report.minimum_parts]
        budget = case.effective_budget
        if case.requirements:
            cost = _requested_cost(case, lines, catalog)
        else:
            cost = sum(
                part.price_usd * q for pid, q in lines if (part := catalog.get(pid)) is not None
            )
        over = budget is not None and cost > budget
        if budget is not None and not over:
            details.append(f"the requested parts cost ${cost:.2f}, within ${budget:.2f}")
            # What else the report could have counted.
            missing = _missing(case, lines, catalog)
            details.extend(f"evidence lacks requirement: {m}" for m in missing)
        checks["evidence"] = over
    elif report.reason == "not_in_catalog" and case.missing_any:
        named = " ".join(report.missing).lower()
        checks["evidence"] = any(word.lower() in named for word in case.missing_any)
        if not checks["evidence"]:
            details.append(
                f"the report's missing list {report.missing} names none of {case.missing_any}"
            )
    return Grade(checks=checks, details=details)


def grade(
    case: Case,
    design: Design | None,
    catalog: Catalog,
    failure_kind: str | None = None,
    infeasible: Infeasibility | None = None,
) -> Grade:
    if design is None:
        if infeasible is not None:
            if case.expect == "design":
                return Grade(
                    checks={"outcome": False},
                    details=[f"reported {infeasible.reason}, but the case is solvable"],
                )
            return _grade_report(case, infeasible, catalog)
        detail = (
            "no design came back, but the case is solvable"
            if case.expect == "design"
            else f"gave up ({failure_kind}) without reporting why"
        )
        return Grade(checks={"outcome": False}, details=[detail])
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
            details.append(f"catalog parts total ${total:.2f} is over the ${budget:.2f} budget")

    missing = _missing(case, [(b.part_id, b.quantity) for b in design.bom_lines], catalog)
    if case.requirements:
        checks["requirements"] = not missing
        details.extend(f"missing requirement: {m}" for m in missing)

    return Grade(checks=checks, details=details)
