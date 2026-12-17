"""Spend limits for the public demo, so visitors can't run up the API bill.

Off unless configured (settings.demo_*), so local development is unlimited. When on:
- a daily cap and a total cap on estimated API spend; a design starts only if the
  spend so far, plus a reserve for each design already running and for this one, fits
- a per-run cap: every model call is metered, and a run that reaches it stops
- a limit on designs per visitor per hour, and on designs running at once

State lives in memory, so a restart (the free host sleeps when idle) resets the daily
and total counts. The backstop is a spend limit on the API key's workspace in the
Anthropic Console, which is monthly, not lifetime; to end the demo for good, revoke
the key or remove it from the host.
"""

import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from app.agent import LLMClient
from app.pricing import PRICES, cost_usd, worst_case_usd


class DemoLimit(Exception):
    """A design wasn't started (or was stopped) to stay within the demo's limits."""

    def __init__(self, message: str, status: int = 429) -> None:
        super().__init__(message)
        self.status = status


class _MeteredMessages:
    def __init__(self, meter: "MeteredClient") -> None:
        self._meter = meter

    def create(self, **kwargs: Any) -> Any:
        # Checked before the call with a pessimistic price for it, so a run's spend never
        # passes its cap (the guard's reservations depend on that).
        worst = worst_case_usd(kwargs, self._meter.price)
        if self._meter.spent_usd + worst > self._meter.run_cap_usd:
            raise DemoLimit(
                "this design used its share of the demo budget before finishing; "
                "try a simpler description",
                status=422,
            )
        try:
            response = self._meter.inner.messages.create(**kwargs)
        except Exception:
            # A failed call (a timeout, say) may still be billed; assume the worst.
            self._meter.spent_usd += worst
            raise
        u = response.usage
        usage = {
            "input": u.input_tokens,
            "output": u.output_tokens,
            "cache_read": u.cache_read_input_tokens or 0,
            "cache_write": u.cache_creation_input_tokens or 0,
        }
        self._meter.spent_usd += cost_usd(usage, self._meter.price)
        return response


class MeteredClient:
    """Wraps a client, adding up what each call costs and refusing calls past run_cap_usd."""

    def __init__(self, inner: LLMClient, price: tuple[float, float], run_cap_usd: float) -> None:
        self.inner = inner
        self.price = price
        self.run_cap_usd = run_cap_usd
        self.spent_usd = 0.0
        self._messages = _MeteredMessages(self)

    @property
    def messages(self) -> _MeteredMessages:
        return self._messages


class SpendGuard:
    def __init__(
        self,
        *,
        model: str,
        daily_cap_usd: float | None,
        total_cap_usd: float | None,
        run_cap_usd: float,
        runs_per_hour: int | None,
        max_concurrent: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if model not in PRICES:
            raise ValueError(f"no price for {model}; the demo spend guard needs one")
        self.price = PRICES[model]
        self.daily_cap_usd = daily_cap_usd
        self.total_cap_usd = total_cap_usd
        self.run_cap_usd = run_cap_usd
        self.runs_per_hour = runs_per_hour
        self.max_concurrent = max_concurrent
        self._clock = clock
        self._lock = threading.Lock()
        self._day = self._today()
        self.spent_today = 0.0
        self.spent_total = 0.0
        self.running = 0
        self._starts: dict[str, deque[float]] = {}

    def _today(self) -> int:
        return int(self._clock() // 86400)  # UTC day number

    def _roll_day(self) -> None:
        if self._today() != self._day:
            self._day, self.spent_today = self._today(), 0.0

    def admit(self, visitor: str) -> None:
        """Count a design as started, or raise DemoLimit if it would break a limit."""
        with self._lock:
            self._roll_day()
            # Each running design might still spend up to the per-run cap.
            reserved = (self.running + 1) * self.run_cap_usd
            if self.total_cap_usd is not None and self.spent_total + reserved > self.total_cap_usd:
                raise DemoLimit(
                    "the live demo has used its budget; the saved examples still work", 503
                )
            if self.daily_cap_usd is not None and self.spent_today + reserved > self.daily_cap_usd:
                raise DemoLimit(
                    "the live demo has used today's budget; try again tomorrow, or open a "
                    "saved example"
                )
            if self.running >= self.max_concurrent:
                raise DemoLimit("the live demo is busy with other designs; try again in a minute")
            if self.runs_per_hour is not None:
                now = self._clock()
                starts = self._starts.setdefault(visitor, deque())
                while starts and starts[0] <= now - 3600:
                    starts.popleft()
                if len(starts) >= self.runs_per_hour:
                    raise DemoLimit(
                        f"the live demo allows {self.runs_per_hour} designs per hour per "
                        "visitor; try again later, or open a saved example"
                    )
                starts.append(now)
            self.running += 1

    def settle(self, spent_usd: float) -> None:
        """A design admitted earlier finished (or failed) after spending this much."""
        with self._lock:
            # Charged to the day it finishes on, so a run crossing midnight isn't lost.
            self._roll_day()
            self.running -= 1
            self.spent_today += spent_usd
            self.spent_total += spent_usd

    def meter(self, client: LLMClient) -> MeteredClient:
        return MeteredClient(client, self.price, self.run_cap_usd)
