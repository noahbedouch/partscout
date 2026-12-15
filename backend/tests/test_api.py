from fastapi.testclient import TestClient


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


def test_design_endpoint_is_stubbed_until_agent_exists(client: TestClient) -> None:
    resp = client.post("/designs", json={"prompt": "a robot car that avoids walls, under $60"})
    assert resp.status_code == 501
