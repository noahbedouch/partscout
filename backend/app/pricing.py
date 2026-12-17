"""Model prices and what a run costs. Used by the live demo's spend guard and the evals."""

# USD per million tokens (input, output), first-party API. Spend guards refuse a model
# that isn't listed, since they can't work without a price.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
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
