import asyncio
import json
from datetime import UTC, datetime, timedelta

from app import auth, jobs, main
from app.archive import Archive, copy_waiting
from app.incidents import open_store
from app.settings import get_settings
from tests.test_archive import FakeTable
from tests.test_incidents import database  # noqa: F401
from tests.test_shared import FakeGraph, FakeStore, api


def test_an_investigation_runs_in_the_background_and_is_polled():
    graph, store = FakeGraph(), FakeStore()

    async def scenario(http):
        main.app.state.jobs = jobs.JobStore()
        main.app.state.background = background = jobs.Background()
        started = await http.post("/v1/investigations", json={"description": "payment is down"})
        address = started.headers["location"]
        first = (await http.get(address)).json()
        # Wait for the work itself, not a clock: CI machines are slower than laptops.
        await asyncio.wait_for(asyncio.gather(*background.tasks), 60)
        return started, first, (await http.get(address)).json()

    started, first, polled = api(graph, store, scenario)
    assert started.status_code == 202
    assert started.json()["status"] == "running" and first["status"] == "running"
    assert polled["status"] == "done"
    assert polled["report"]["report"] == "payments-api is down"
    assert polled["report"]["incident_id"] in store.saved


def test_a_failed_investigation_says_so():
    class Broken(FakeGraph):
        async def ainvoke(self, start, config):
            raise RuntimeError("the model is gone")

    async def scenario(http):
        main.app.state.jobs = jobs.JobStore()
        main.app.state.background = background = jobs.Background()
        address = (await http.post("/v1/investigations", json={"description": "x"})).headers[
            "location"
        ]
        await asyncio.gather(*background.tasks)
        return (await http.get(address)).json(), (
            await http.get("/v1/investigations/nope")
        ).status_code

    job, missing = api(Broken(), FakeStore(), scenario)
    assert (job["status"], job["error"], missing) == ("failed", "RuntimeError", 404)


def test_jobs_are_shared_through_redis():
    class FakeRedis:
        def __init__(self):
            self.data = {}

        async def set(self, key, value, ex):
            self.data[key] = value

        async def get(self, key):
            return self.data.get(key)

    redis = FakeRedis()
    here, there = jobs.JobStore(redis), jobs.JobStore(redis)
    asyncio.run(here.put(jobs.Job(id="a", status="done")))
    assert asyncio.run(there.get("a")).status == "done"


def test_a_job_whose_api_died_is_reported_lost():
    hour_ago = datetime.now(UTC) - timedelta(hours=1)
    old = jobs.Job(id="old", started_at=hour_ago, updated_at=hour_ago, client="anonymous")

    async def scenario(http):
        main.app.state.jobs = store = jobs.JobStore()
        store.local["old"] = old.model_dump_json()  # as if put an hour ago
        return (await http.get("/v1/investigations/old")).json()

    job = api(FakeGraph(), FakeStore(), scenario)
    assert (job["status"], job["error"]) == ("failed", "lost: the api restarted")


def test_another_clients_key_sees_neither_incidents_nor_jobs(database, monkeypatch):  # noqa: F811
    alpha_key, beta_key = "op-alpha", "op-beta"
    keys = {
        "alpha": {"sha256": auth.digest(alpha_key), "per_minute": 100},
        "beta": {"sha256": auth.digest(beta_key), "per_minute": 100},
    }
    monkeypatch.setenv("OPSPILOT_AUTH", "on")
    monkeypatch.setenv("API_KEYS", json.dumps(keys))
    # The database fixture already read settings, while auth was still off.
    get_settings.cache_clear()
    auth.clients.cache_clear()
    monkeypatch.setattr(auth, "WINDOW", auth.Window())
    alpha = {"Authorization": f"Bearer {alpha_key}"}
    beta = {"Authorization": f"Bearer {beta_key}"}

    async def scenario(http):
        async with open_store() as store:
            main.app.state.store = store
            main.app.state.jobs = jobs.JobStore()
            main.app.state.background = background = jobs.Background()
            main.app.state.archive = Archive(FakeTable())
            started = await http.post(
                "/v1/investigations",
                json={"description": "alpha payment is down"},
                headers=alpha,
            )
            await asyncio.wait_for(asyncio.gather(*background.tasks), 60)
            job_id = started.json()["id"]
            own_job = await http.get(f"/v1/investigations/{job_id}", headers=alpha)
            foreign_job = await http.get(f"/v1/investigations/{job_id}", headers=beta)
            incident_id = own_job.json()["report"]["incident_id"]
            await store.save(
                "beta-row",
                "beta only",
                {
                    "incident_id": "beta-row",
                    "route": "both",
                    "report": "beta only",
                    "sources": [],
                    "steps": [],
                },
                client="beta",
            )
            alpha_list = await http.get("/v1/incidents", headers=alpha)
            beta_list = await http.get("/v1/incidents", headers=beta)
            feedback, decision = {"helpful": True}, {"approve": True}
            await copy_waiting(store, main.app.state.archive)
            alpha_archive = await http.get("/v1/incidents/archive", headers=alpha)
            beta_archive = await http.get("/v1/incidents/archive", headers=beta)
            return {
                "started": started.status_code,
                "own_job": own_job.status_code,
                "foreign_job": foreign_job.status_code,
                "incident_id": incident_id,
                "alpha_list": [i["description"] for i in alpha_list.json()["incidents"]],
                "beta_list": [i["description"] for i in beta_list.json()["incidents"]],
                "alpha_own": (
                    await http.get(f"/v1/incident/{incident_id}", headers=alpha)
                ).status_code,
                "alpha_foreign": (
                    await http.get("/v1/incident/beta-row", headers=alpha)
                ).status_code,
                "beta_foreign": (
                    await http.get(f"/v1/incident/{incident_id}", headers=beta)
                ).status_code,
                "beta_own": (await http.get("/v1/incident/beta-row", headers=beta)).status_code,
                "alpha_feedback": (
                    await http.post(
                        f"/v1/incident/{incident_id}/feedback", json=feedback, headers=alpha
                    )
                ).status_code,
                "beta_feedback": (
                    await http.post(
                        f"/v1/incident/{incident_id}/feedback", json=feedback, headers=beta
                    )
                ).status_code,
                "alpha_decision": (
                    await http.post(
                        f"/v1/investigations/{job_id}/decision", json=decision, headers=alpha
                    )
                ).status_code,
                "beta_decision": (
                    await http.post(
                        f"/v1/investigations/{job_id}/decision", json=decision, headers=beta
                    )
                ).status_code,
                "alpha_archive": [i["incident_id"] for i in alpha_archive.json()["incidents"]],
                "beta_archive": [i["incident_id"] for i in beta_archive.json()["incidents"]],
            }

    # The archive is filled after the lists above, inside the same store. Do it in the scenario.
    try:
        found = api(FakeGraph(), FakeStore(), scenario)
    finally:
        auth.clients.cache_clear()
    assert found["started"] == 202
    assert (found["own_job"], found["foreign_job"]) == (200, 404)
    assert found["alpha_list"] == ["alpha payment is down"]
    assert found["beta_list"] == ["beta only"]
    assert (found["alpha_own"], found["beta_own"]) == (200, 200)
    assert (found["alpha_foreign"], found["beta_foreign"]) == (404, 404)
    # The owner is told there is no trace. The other client is told there is no incident.
    assert (found["alpha_feedback"], found["beta_feedback"]) == (409, 404)
    # The owner's job is finished, so a decision conflicts. The other client is told it is absent.
    assert (found["alpha_decision"], found["beta_decision"]) == (409, 404)
    assert found["alpha_archive"] == [found["incident_id"]]
    assert found["beta_archive"] == ["beta-row"]


def test_two_clients_with_one_complaint_get_their_own_reports(monkeypatch):
    """Sharing saves money inside one client; across clients it would hand over a report the
    other client may not read back."""
    keys = {
        name: {"sha256": auth.digest(f"op-{name}"), "per_minute": 100} for name in ("alpha", "beta")
    }
    monkeypatch.setenv("OPSPILOT_AUTH", "on")
    monkeypatch.setenv("API_KEYS", json.dumps(keys))
    get_settings.cache_clear()
    auth.clients.cache_clear()
    monkeypatch.setattr(auth, "WINDOW", auth.Window())
    graph, store = FakeGraph(), FakeStore()

    async def scenario(http):
        body = {"description": "payment is down"}
        headers = {name: {"Authorization": f"Bearer op-{name}"} for name in ("alpha", "beta")}
        replies = await asyncio.gather(
            *(http.post("/v1/incident", json=body, headers=headers[n]) for n in ("alpha", "beta"))
        )
        ids = [r.json()["incident_id"] for r in replies]
        own = [
            (await http.get(f"/v1/incident/{i}", headers=headers[n])).status_code
            for i, n in zip(ids, ("alpha", "beta"), strict=True)
        ]
        return ids, own

    ids, own = api(graph, store, scenario)
    assert graph.runs == 2 and len(set(ids)) == 2
    assert own == [200, 200]
    assert sorted(store.owners.values()) == ["alpha", "beta"]
