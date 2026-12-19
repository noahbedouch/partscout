"""Model prices and what a run costs. Used by the live demo's spend guard and the evals."""

import json
from typing import Any

# USD per million tokens (input, output), first-party API. Spend guards refuse a model
# that isn't listed, since they can't work without a price.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
}


def usage_of(response: Any) -> dict[str, int]:
    """The token counts cost_usd needs, from an SDK response (cache fields can be None)."""
    u = response.usage
    return {
        "input": u.input_tokens,
        "output": u.output_tokens,
        "cache_read": u.cache_read_input_tokens or 0,
        "cache_write": u.cache_creation_input_tokens or 0,
    }


def cost_usd(usage: dict[str, int], price: tuple[float, float]) -> float:
    """Dollars for a usage total. Cache writes bill at 1.25x input, cache reads at 0.1x."""
    p_in, p_out = price
    dollars = (
        usage["input"] * p_in
        + usage["cache_write"] * p_in * 1.25
        + usage["cache_read"] * p_in * 0.1
        + usage["output"] * p_out
    ) / 1_000_000
    return round(dollars, 6)


def worst_case_usd(request: dict[str, Any], price: tuple[float, float]) -> float:
    """A pessimistic price for one model call before it's made: the full max_tokens of
    output, plus the request's input at one token per 3 characters (real text runs
    nearer 4) billed at the cache-write rate, the highest input rate."""
    p_in, p_out = price
    chars = len(json.dumps(request, default=str))
    return (chars / 3 * p_in * 1.25 + int(request.get("max_tokens", 0)) * p_out) / 1e6
