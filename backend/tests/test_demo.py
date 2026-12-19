"""The public demo's spend limits (app.demo)."""

from typing import Any

import pytest

from app.demo import DemoLimit, MeteredClient, SpendGuard
from tests.fakes import FakeClient, FakeResponse, FakeUsage, text


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def make_guard(clock: Clock, **kw: Any) -> SpendGuard:
    opts: dict[str, Any] = {
        "model": "claude-haiku-5-5",
        "daily_cap_usd": 0.25,
        "total_cap_usd": 2.0,
        "run_cap_usd": 0.03,
        "runs_per_hour": 5,
        "max_concurrent": 2,
        "clock": clock,
        **kw,
    }
    return SpendGuard(**opts)


def test_guard_stops_at_the_daily_cap_and_resets_the_next_day() -> None:
    clock = Clock()
    guard = make_guard(clock, runs_per_hour=None)
    for _ in range(8):  # 8 x $0.03 = $0.24; one more reserve would pass $0.25
        guard.admit("a")
        guard.settle(0.03)
    with pytest.raises(DemoLimit, match="today's budget"):
        guard.admit("a")
    clock.now += 86400
    guard.admit("a")


def test_guard_stops_at_the_total_cap() -> None:
    guard = make_guard(Clock(), daily_cap_usd=None, runs_per_hour=None, total_cap_usd=0.1)
    for _ in range(3):
        guard.admit("a")
        guard.settle(0.03)
    with pytest.raises(DemoLimit) as exc:
        guard.admit("a")
    assert exc.value.status == 503


def test_guard_reserves_for_designs_still_running() -> None:
    guard = make_guard(Clock(), daily_cap_usd=0.07, runs_per_hour=None)
    guard.admit("a")
    guard.admit("b")  # 2 x $0.03 reserved
    with pytest.raises(DemoLimit):
        guard.admit("c")
    guard.settle(0.001)
    guard.settle(0.001)
    guard.admit("c")


def test_guard_limits_designs_per_visitor_per_hour() -> None:
    clock = Clock()
    guard = make_guard(clock, runs_per_hour=2, max_concurrent=5)
    for _ in range(2):
        guard.admit("a")
        guard.settle(0.0)
    with pytest.raises(DemoLimit, match="per hour"):
        guard.admit("a")
    guard.admit("b")  # another visitor
    guard.settle(0.0)
    clock.now += 3601
    guard.admit("a")


def test_guard_limits_concurrent_designs() -> None:
    guard = make_guard(Clock(), max_concurrent=1)
    guard.admit("a")
    with pytest.raises(DemoLimit, match="busy"):
        guard.admit("b")


def test_guard_refuses_a_model_without_a_price() -> None:
    with pytest.raises(ValueError):
        make_guard(Clock(), model="some-unpriced-model")


def test_a_run_crossing_midnight_is_charged_to_the_new_day() -> None:
    clock = Clock()
    clock.now = 86400 * 20 - 10  # ten seconds before UTC midnight
    guard = make_guard(clock, daily_cap_usd=0.05, runs_per_hour=None)
    guard.admit("a")
    clock.now += 20
    guard.settle(0.03)
    assert guard.spent_today == pytest.approx(0.03)
    with pytest.raises(DemoLimit):  # $0.03 spent + $0.03 reserve is over $0.05
        guard.admit("b")


def test_metered_client_never_lets_a_run_pass_its_cap() -> None:
    # Each call may output up to 16,000 tokens ($0.008) and actually uses 12,000 ($0.006).
    used = FakeUsage(input_tokens=0, output_tokens=12_000)
    inner = FakeClient([FakeResponse([text("x")], usage=used) for _ in range(10)])
    metered = MeteredClient(inner, (0.10, 0.50), run_cap_usd=0.03)
    calls = 0
    with pytest.raises(DemoLimit):
        while True:
            metered.messages.create(messages=[], max_tokens=16_000)
            calls += 1
    # 4 calls = $0.024; a 5th could cost up to $0.008 more, past $0.03, so it isn't made.
    assert calls == 4 and metered.spent_usd == pytest.approx(0.024)


def test_metered_client_charges_the_worst_case_for_a_failed_call() -> None:
    class Failing:
        class messages:  # noqa: N801 - mimics the SDK attribute
            @staticmethod
            def create(**kwargs: Any) -> Any:
                raise TimeoutError

    metered = MeteredClient(Failing(), (0.10, 0.50), run_cap_usd=0.03)
    with pytest.raises(TimeoutError):
        metered.messages.create(messages=[], max_tokens=16_000)
    assert metered.spent_usd >= 0.008
