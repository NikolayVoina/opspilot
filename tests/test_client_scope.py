"""Each API-key client sees only its own incidents, jobs and feedback, on every /v1 route.

The table below lists every route that names an object by id. A route added later without an
entry fails the first test, so a new route cannot skip the check by being forgotten. Each one is
called twice: with the owner's key (it works) and with another client's key (404, as if the object
did not exist, so the answer does not even confirm that the id is real).
"""

import asyncio
import json
from datetime import UTC, datetime

import pytest

from app import auth, jobs, main, quality
from app.approvals import ApprovalStore
from app.archive import Archive
from app.incidents import open_store
from app.settings import get_settings
from tests.test_approval import build, model
from tests.test_archive import FakeTable
from tests.test_incidents import database  # noqa: F401
from tests.test_shared import FakeStore, api

# Method and path -> the body to send, and the status the owner gets.
CALLS: dict[tuple[str, str], tuple[dict | None, int]] = {
    ("GET", "/v1/investigations/{job_id}"): (None, 200),
    ("POST", "/v1/investigations/{job_id}/decision"): ({"approve": True}, 202),
    ("GET", "/v1/incident/{incident_id}"): (None, 200),
    ("POST", "/v1/incident/{incident_id}/feedback"): ({"helpful": True}, 200),
}
# Routes that list objects: the other client's objects must not be in them.
LISTS = ["/v1/incidents", "/v1/incidents/archive"]
KEYS = {name: f"op-{name}" for name in ("alpha", "beta")}


def v1_routes() -> set[tuple[str, str]]:
    """Every /v1 route the api publishes, read from its OpenAPI document."""
    paths = main.app.openapi()["paths"]
    return {
        (method.upper(), path)
        for path, methods in paths.items()
        if path.startswith("/v1/")
        for method in methods
    }


def test_every_route_that_names_an_object_is_checked():
    named = {(m, p) for m, p in v1_routes() if "{" in p}
    assert named == set(CALLS), "add the new route to CALLS, with its body and owner's status"
    listing = {p for m, p in v1_routes() if m == "GET" and "{" not in p}
    assert listing == set(LISTS), "add the new list to LISTS"


@pytest.fixture
def two_clients(monkeypatch):
    keys = {name: {"sha256": auth.digest(key), "per_minute": 1000} for name, key in KEYS.items()}
    monkeypatch.setenv("OPSPILOT_AUTH", "on")
    monkeypatch.setenv("API_KEYS", json.dumps(keys))
    get_settings.cache_clear()
    auth.clients.cache_clear()
    monkeypatch.setattr(auth, "WINDOW", auth.Window())
    monkeypatch.setattr(quality, "record_feedback", lambda *args: None)
    yield {name: {"Authorization": f"Bearer {key}"} for name, key in KEYS.items()}
    auth.clients.cache_clear()


def report(incident_id: str) -> dict:
    return {
        "incident_id": incident_id,
        "route": "both",
        "report": f"report {incident_id}",
        "sources": [],
        "steps": [],
        "trace_id": "0" * 32,
    }


def test_another_clients_key_finds_nothing_on_any_route(database, two_clients):  # noqa: F811
    alpha, beta = two_clients["alpha"], two_clients["beta"]
    table = FakeTable()

    async def scenario(http):
        async with open_store() as store:
            state = main.app.state
            state.store, state.approvals = store, ApprovalStore(store.engine)
            state.jobs, state.background = jobs.JobStore(), jobs.Background()
            state.archive = Archive(table)
            # Alpha's objects: a job waiting for approval, an incident in hot storage, and an
            # incident that only the archive still has (the server was replaced since).
            body = {"description": "alpha: payments-api is broken", "approval": True}
            started = await http.post("/v1/investigations", json=body, headers=alpha)
            await asyncio.wait_for(asyncio.gather(*state.background.tasks), 60)
            await store.save("hot", "alpha: hot", report("hot"), client="alpha")
            state.archive.save("cold", datetime.now(UTC), "alpha: cold", report("cold"), "alpha")
            ids = {"job_id": [started.json()["id"]], "incident_id": ["hot", "cold"]}

            results = []
            for (method, path), (body, owner_status) in CALLS.items():
                name = path.split("{")[1].split("}")[0]
                for value in ids[name]:
                    url = path.replace(f"{{{name}}}", value)
                    # The other client first: its call must change nothing for the owner.
                    other = await http.request(method, url, json=body, headers=beta)
                    owner = await http.request(method, url, json=body, headers=alpha)
                    results.append(
                        (method, url, other.status_code, owner.status_code, owner_status)
                    )
            await asyncio.wait_for(asyncio.gather(*state.background.tasks), 60)
            pages = {
                path: {
                    who: [
                        i["description"]
                        for i in (await http.get(path, headers=h)).json()["incidents"]
                    ]
                    for who, h in (("alpha", alpha), ("beta", beta))
                }
                for path in LISTS
            }
            return results, pages

    results, pages = api(build(model()), FakeStore(), scenario)
    for method, url, other, owner, expected in results:
        assert other == 404, f"{method} {url} answered {other} to another client"
        assert owner == expected, f"{method} {url} answered {owner} to its owner"
    for path, seen in pages.items():
        assert seen["beta"] == [], f"{path} showed alpha's incidents to beta"
    assert "alpha: hot" in pages["/v1/incidents"]["alpha"]
    assert "alpha: cold" in pages["/v1/incidents/archive"]["alpha"]
