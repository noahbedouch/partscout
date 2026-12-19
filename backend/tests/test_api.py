from typing import Any

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

from app import agent
from app import main as main_module
from app.catalog import Catalog
from app.demo import MeteredClient
from app.models import Design, DesignRequest, DesignResult, Infeasibility, RunStats
from tests.fakes import Clock, FakeClient, make_guard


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
        return DesignResult(design=design, stats=RunStats(model="fake"))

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
        return DesignResult(infeasible=report, stats=RunStats(model="fake"))

    monkeypatch.setattr(agent, "run_design", fake_run)
    resp = client.post("/designs", json={"prompt": "a racing drone with brushless motors"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["design"] is None and body["infeasible"]["missing"] == ["brushless"]


def test_design_result_needs_exactly_one_outcome() -> None:
    with pytest.raises(ValueError):
        DesignResult(stats=RunStats(model="m"))


def test_design_endpoint_maps_agent_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_run(request: DesignRequest, catalog: Catalog, **_: Any) -> DesignResult:
        raise agent.AgentError("no accepted design", "iteration_cap")

    monkeypatch.setattr(agent, "run_design", failing_run)
    resp = client.post("/designs", json={"prompt": "a robot car that avoids walls"})
    assert resp.status_code == 422
    assert "no accepted design" in resp.json()["detail"]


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


def test_client_api_error_at_setup_is_a_client_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any API error while building the client is reported as a client problem (503),
    not mapped like an error from a design run."""
    guard = make_guard(Clock(), max_concurrent=1)
    monkeypatch.setattr(main_module, "guard", guard)

    def unreachable(**_: Any) -> Any:
        raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.test"))

    monkeypatch.setattr(agent, "default_client", unreachable)
    resp = client.post("/designs", json={"prompt": "a robot car that avoids walls"})
    assert resp.status_code == 503
    assert resp.json()["detail"].startswith("LLM client error: ")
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
