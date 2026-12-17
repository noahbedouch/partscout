from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import agent
from app.catalog import Catalog
from app.models import Design, DesignRequest, DesignResult, Infeasibility, RunStats


def test_health(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}


def test_list_parts_filtered(client: TestClient) -> None:
    resp = client.get("/parts", params={"category": "battery"})
    assert resp.status_code == 200
    body = resp.json()
    assert body and all(p["category"] == "battery" for p in body)


def test_list_parts_rejects_unknown_category(client: TestClient) -> None:
    assert client.get("/parts", params={"category": "spaceship"}).status_code == 422


def test_get_part(client: TestClient) -> None:
    assert client.get("/parts/hc-sr04").json()["mpn"] == "HC-SR04"
    assert client.get("/parts/nope").status_code == 404


def test_design_endpoint_validates_input(client: TestClient) -> None:
    assert client.post("/designs", json={"prompt": "short"}).status_code == 422


def test_design_endpoint_returns_agent_result(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(request: DesignRequest, catalog: Catalog, **_: Any) -> DesignResult:
        design = Design(project=request.prompt, subsystems=[], bom_lines=[], total_cost_usd=0)
        stats = RunStats(
            model="fake",
            iterations=1,
            tool_calls=1,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            rejected_submissions=0,
            verification_rounds=0,
        )
        return DesignResult(design=design, stats=stats)

    monkeypatch.setattr(agent, "run_design", fake_run)
    resp = client.post("/designs", json={"prompt": "a robot car that avoids walls"})
    assert resp.status_code == 200
    assert resp.json()["design"]["project"] == "a robot car that avoids walls"


def test_design_endpoint_returns_infeasibility(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(request: DesignRequest, catalog: Catalog, **_: Any) -> DesignResult:
        report = Infeasibility(
            reason="not_in_catalog", explanation="No brushless motors.", missing=["brushless"]
        )
        stats = RunStats(
            model="fake",
            iterations=1,
            tool_calls=1,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            rejected_submissions=0,
            verification_rounds=0,
        )
        return DesignResult(infeasible=report, stats=stats)

    monkeypatch.setattr(agent, "run_design", fake_run)
    resp = client.post("/designs", json={"prompt": "a racing drone with brushless motors"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["design"] is None and body["infeasible"]["missing"] == ["brushless"]


def test_design_result_needs_exactly_one_outcome() -> None:
    stats = RunStats(
        model="m",
        iterations=0,
        tool_calls=0,
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
        rejected_submissions=0,
        verification_rounds=0,
    )
    with pytest.raises(ValueError):
        DesignResult(stats=stats)


def test_design_endpoint_maps_agent_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_run(request: DesignRequest, catalog: Catalog, **_: Any) -> DesignResult:
        raise agent.AgentError("no accepted design", "iteration_cap")

    monkeypatch.setattr(agent, "run_design", failing_run)
    resp = client.post("/designs", json={"prompt": "a robot car that avoids walls"})
    assert resp.status_code == 422
    assert "no accepted design" in resp.json()["detail"]


# The demo spend guard (app.demo).

from app import main as main_module  # noqa: E402
from app.demo import DemoLimit, MeteredClient, SpendGuard  # noqa: E402
from tests.fakes import FakeClient, FakeResponse, FakeUsage, text  # noqa: E402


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


def test_client_setup_failure_frees_the_slot(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = make_guard(Clock(), max_concurrent=1)
    monkeypatch.setattr(main_module, "guard", guard)

    def broken(**_: Any) -> Any:
        raise RuntimeError("bad config")

    monkeypatch.setattr(agent, "default_client", broken)
    with pytest.raises(RuntimeError):
        client.post("/designs", json={"prompt": "a robot car that avoids walls"})
    assert guard.running == 0


def test_design_endpoint_refuses_past_the_demo_limits(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = make_guard(Clock(), runs_per_hour=1)
    monkeypatch.setattr(main_module, "guard", guard)
    monkeypatch.setattr(agent, "default_client", lambda **_: FakeClient([]))
    spent: list[float] = []

    def fake_run(request: DesignRequest, catalog: Catalog, **kw: Any) -> DesignResult:
        assert isinstance(kw["client"], MeteredClient)
        kw["client"].spent_usd = 0.002
        spent.append(0.002)
        raise agent.AgentError("gave up", "stalled")

    monkeypatch.setattr(agent, "run_design", fake_run)
    body = {"prompt": "a robot car that avoids walls"}
    assert client.post("/designs", json=body).status_code == 422  # ran, then failed
    assert guard.spent_today == pytest.approx(0.002) and guard.running == 0
    resp = client.post("/designs", json=body)
    assert resp.status_code == 429 and "per hour" in resp.json()["detail"]
    assert len(spent) == 1
