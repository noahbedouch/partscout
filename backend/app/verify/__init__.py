"""Verification engine: deterministic checks on a Design.

The model proposes; this code checks. Each finding is an Issue: errors go back to
the agent with specific messages so it can revise, warnings ship with the design.
Checks use only catalog specs and the wiring the agent declared, never LLM output.
"""

from dataclasses import dataclass

from app.catalog import Catalog
from app.models import Design, Issue, PowerStep, SignalConnection
from app.verify.budget import check_budget, infer_budget
from app.verify.context import Context, split_issues, unique
from app.verify.power import PowerChecker, check_motor_links, check_power, supply_steps
from app.verify.signals import check_signals

__all__ = [
    "Verification",
    "dry_run_power",
    "infer_budget",
    "split_issues",
    "verify",
    "verify_design",
]


@dataclass
class Verification:
    issues: list[Issue]
    power: PowerChecker  # the completed power checks, with the wiring they resolved

    def steps(self) -> list[PowerStep]:
        """Power wiring instructions for an accepted design, one step per supply unit,
        built from its verified connections and the same voltage and current numbers
        the checks used."""
        return supply_steps(self.power)


def verify(design: Design, catalog: Catalog, budget_usd: float | None) -> Verification:
    ctx = Context.build(design, catalog)
    power = check_power(ctx)
    check_signals(ctx)
    check_budget(ctx, budget_usd)
    return Verification(unique(ctx.issues), power)


def verify_design(design: Design, catalog: Catalog, budget_usd: float | None) -> list[Issue]:
    return verify(design, catalog, budget_usd).issues


def dry_run_power(
    draft: Design, catalog: Catalog, motor_links: list[SignalConnection]
) -> Verification:
    """The check_power tool: only the power checks, on a draft that may be unfinished,
    plus a check that every motor has a driver link in `motor_links` (the rows as
    sent), since motor current is only counted through one."""
    ctx = Context.build(draft, catalog)
    power = check_power(ctx)
    check_motor_links(ctx, motor_links)
    return Verification(unique(ctx.issues), power)
