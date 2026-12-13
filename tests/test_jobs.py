import asyncio
from datetime import UTC, datetime, timedelta

from app import jobs, main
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
    old = jobs.Job(id="old", started_at=hour_ago, updated_at=hour_ago)

    async def scenario(http):
        main.app.state.jobs = store = jobs.JobStore()
        store.local["old"] = old.model_dump_json()  # as if put an hour ago
        return (await http.get("/v1/investigations/old")).json()

    job = api(FakeGraph(), FakeStore(), scenario)
    assert (job["status"], job["error"]) == ("failed", "lost: the api restarted")
