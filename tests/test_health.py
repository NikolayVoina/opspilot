import asyncio

import pytest
from fastapi.testclient import TestClient

from app import health, main


def test_livez_checks_nothing_else():
    reply = TestClient(main.app).get("/livez")
    assert (reply.status_code, reply.json()) == (200, {"status": "ok"})


@pytest.fixture(autouse=True)
def no_store_or_redis():
    """Other tests leave fakes on the app; these check only what they set."""
    main.app.state.store = None
    main.app.state.redis = None


def test_readyz_names_what_is_down(monkeypatch):
    async def fine() -> None:
        return None

    async def broken() -> None:
        raise ConnectionError

    monkeypatch.setattr(health, "runbooks", lambda: fine)
    monkeypatch.setattr(health, "gateway", lambda: broken)
    reply = TestClient(main.app).get("/readyz")
    assert reply.status_code == 503
    assert reply.json() == {
        "ready": False,
        "checks": {"runbooks": "ok", "gateway": "ConnectionError"},
    }


def test_a_check_that_hangs_says_so(monkeypatch):
    monkeypatch.setattr(health, "TIMEOUT", 0.05)

    async def hangs() -> None:
        await asyncio.sleep(1)

    assert asyncio.run(health.run_checks({"slow": hangs})) == {"slow": "no answer in 0.05 s"}


def test_a_request_past_the_time_limit_gets_504(monkeypatch):
    monkeypatch.setattr(main, "REQUEST_TIMEOUT", 0.05)
    monkeypatch.setattr(health, "runbooks", lambda: lambda: asyncio.sleep(1))
    monkeypatch.setattr(health, "TIMEOUT", 5)
    reply = TestClient(main.app).get("/readyz")
    assert reply.status_code == 504


@pytest.mark.parametrize("path", ["/livez", "/readyz", "/health"])
def test_probes_need_no_key(path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_AUTH", "on")
    monkeypatch.setattr(health, "runbooks", lambda: lambda: asyncio.sleep(0))
    monkeypatch.setattr(health, "gateway", lambda: lambda: asyncio.sleep(0))
    assert TestClient(main.app).get(path).status_code == 200
