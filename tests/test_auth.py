import json

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app import auth, main

KEY = "op-test-key"


def small_app() -> FastAPI:
    """One guarded route and one open one, so the tests need no store, Redis or model."""
    app = FastAPI()

    @app.get("/thing", dependencies=[Depends(auth.caller)])
    def thing() -> dict:
        return {"ok": True}

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    return app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("OPSPILOT_AUTH", "on")
    monkeypatch.setenv(
        "API_KEYS", json.dumps({"tester": {"sha256": auth.digest(KEY), "per_minute": 2}})
    )
    auth.clients.cache_clear()
    monkeypatch.setattr(auth, "WINDOW", auth.Window())
    yield TestClient(small_app())
    auth.clients.cache_clear()


def test_a_route_without_a_key_is_refused(client):
    reply = client.get("/thing")
    assert reply.status_code == 401
    assert reply.headers["www-authenticate"] == "Bearer"


def test_a_wrong_key_is_refused(client):
    assert client.get("/thing", headers={"Authorization": "Bearer op-other"}).status_code == 401


def test_an_open_route_needs_no_key(client):
    assert client.get("/health").status_code == 200


def test_a_client_past_its_limit_waits(client):
    first = client.get("/thing", headers={"Authorization": f"Bearer {KEY}"})
    second = client.get("/thing", headers={"X-API-Key": KEY})
    third = client.get("/thing", headers={"X-API-Key": KEY})
    assert [first.status_code, second.status_code, third.status_code] == [200, 200, 429]
    assert 1 <= int(third.headers["retry-after"]) <= 60


def test_every_route_but_the_probes_and_metrics_needs_a_key(monkeypatch):
    monkeypatch.setenv("OPSPILOT_AUTH", "on")
    # The A2A Agent Card is how other agents find out that they need a key at all.
    open_paths = {"/health", "/livez", "/readyz", "/.well-known/agent-card.json"}
    api = TestClient(main.app)
    for path, methods in main.app.openapi()["paths"].items():
        if path in open_paths:
            continue
        for method in methods:
            reply = api.request(method.upper(), path.replace("{incident_id}", "x"))
            assert reply.status_code == 401, (method, path)


def test_the_api_lives_under_v1():
    paths = set(main.app.openapi()["paths"])
    assert {"/v1/ask", "/v1/incident", "/v1/incidents", "/v1/incident/{incident_id}"} <= paths
    assert "/ask" not in paths
