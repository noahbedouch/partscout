"""Budget check, plus pulling a budget out of the project description."""

import re

from app.verify.context import Context

# "under $250", "budget of $80", "max $40", "less than $1,000", "< $60"
_BUDGET = re.compile(
    r"(?:under|below|less than|at most|within|budget(?: of| is|:)?|max(?:imum)?(?: of)?|<)"
    r"\s*\$\s?(\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)


def infer_budget(prompt: str) -> float | None:
    match = _BUDGET.search(prompt)
    return float(match.group(1).replace(",", "")) if match else None


def check_budget(ctx: Context, budget_usd: float | None) -> None:
    total = ctx.design.total_cost_usd
    if budget_usd is None or total <= budget_usd:
        return
    priciest = sorted(
        ((ctx.parts[pid].price_usd * n, pid) for pid, n in ctx.qty.items()), reverse=True
    )[:3]
    top = ", ".join(f"{pid} ${cost:.2f}" for cost, pid in priciest)
    ctx.error(
        "budget",
        f"catalog parts total ${total:.2f}, ${total - budget_usd:.2f} over the "
        f"${budget_usd:.2f} budget; "
        f"biggest costs: {top}",
    )
