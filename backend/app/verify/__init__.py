"""Verification engine: deterministic checks on a Design.

The model proposes; this code checks. Each finding is an Issue: errors go back to
the agent with specific messages so it can revise, warnings ship with the design.
Checks use only catalog specs and the wiring the agent declared, never LLM output.
"""

from app.catalog import Catalog
from app.models import Design, Issue
from app.verify.budget import check_budget, infer_budget
from app.verify.context import Context
from app.verify.power import check_power, power_steps
from app.verify.signals import check_signals

__all__ = ["infer_budget", "power_steps", "verify_design"]


def verify_design(design: Design, catalog: Catalog, budget_usd: float | None) -> list[Issue]:
    ctx = Context.build(design, catalog)
    check_power(ctx)
    check_signals(ctx)
    check_budget(ctx, budget_usd)
    # One finding per distinct message: some checks run per connection and can repeat.
    unique: dict[tuple[str, str, str], Issue] = {}
    for issue in ctx.issues:
        unique.setdefault((issue.check, issue.severity, issue.message), issue)
    return list(unique.values())
