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
    def fake_run(request: DesignRequest, catalog: Catalog) -> DesignResult:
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
    def fake_run(request: DesignRequest, catalog: Catalog) -> DesignResult:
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
    def failing_run(request: DesignRequest, catalog: Catalog) -> DesignResult:
        raise agent.AgentError("no accepted design", "iteration_cap")

    monkeypatch.setattr(agent, "run_design", failing_run)
    resp = client.post("/designs", json={"prompt": "a robot car that avoids walls"})
    assert resp.status_code == 422
    assert "no accepted design" in resp.json()["detail"]
