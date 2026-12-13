"""Jobs, share claims and rate limits live on a Redis that does not evict them, and a job that
waits for a person is also in the database, next to its checkpoint.

LiteLLM's reply cache is a different Redis, with allkeys-lru. The tests below run the eviction
policies of both Redis servers, as the chart and Compose start them, on a real Redis (TEST_REDIS_URL
in CI), and show what each does to a waiting job when memory runs out. Then they take Redis away
altogether and check that a paused investigation can still be found, decided and finished.
"""

import asyncio
import os
import re
from pathlib import Path

import fakeredis
import pytest
import yaml
from redis import Redis as SyncRedis
from redis.asyncio import Redis
from redis.exceptions import OutOfMemoryError

from app import jobs, main
from app.approvals import ApprovalStore
from app.incidents import open_store
from app.jobs import DAY, Job, JobStore
from tests.test_approval import build, model
from tests.test_incidents import database  # noqa: F401
from tests.test_shared import FakeStore, api

PLATFORM = Path("deploy/helm/opspilot/templates/platform.yaml")
APP = Path("deploy/helm/opspilot/templates/app.yaml")
COMPOSE = Path("docker-compose.yml")


def flag(words: list[str], name: str) -> str:
    return words[words.index(name) + 1]


def chart_redis(name: str) -> list[str]:
    """The words a Redis Deployment of the chart starts with."""
    text = PLATFORM.read_text(encoding="utf-8")
    block = text.split(f"kind: Deployment\nmetadata:\n  name: {name}\n", 1)[1].split("\n---", 1)[0]
    found = re.search(r"args: \[(.*?)\]", block, re.DOTALL)
    assert found, f"no args for {name}"
    return [w.strip().strip('"') for w in found.group(1).replace("\n", " ").split(",")]


def compose_redis(name: str) -> list[str]:
    return [
        str(w)
        for w in yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"][name]["command"]
    ]


def megabytes(value: str) -> int:
    number, unit = re.fullmatch(r"(\d+)(mb|gb)", value.lower()).groups()  # type: ignore[union-attr]
    return int(number) * (1024 if unit == "gb" else 1)


def test_each_redis_has_the_policy_its_data_needs():
    for words in (chart_redis("redis"), compose_redis("redis")):
        assert flag(words, "--maxmemory-policy") == "allkeys-lru"
    for words in (chart_redis("redis-state"), compose_redis("redis-state")):
        # Never drops a key before its TTL; a full memory refuses writes instead.
        assert flag(words, "--maxmemory-policy") == "noeviction"
        # Its own budget, not the reply cache's 64 MiB.
        assert megabytes(flag(words, "--maxmemory")) >= 256
    # The api's jobs go to redis-state; LiteLLM's cache stays on redis.
    assert "@redis-state:6379" in APP.read_text(encoding="utf-8")
    assert "name: REDIS_HOST, value: redis }" in PLATFORM.read_text(encoding="utf-8")
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    assert "@redis-state:6379" in services["api"]["environment"]["REDIS_URL"]
    assert services["litellm"]["environment"]["REDIS_HOST"] == "redis"


@pytest.fixture
def real_redis():
    """A real Redis with a small memory budget, put back as it was afterwards."""
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("needs a real Redis: set TEST_REDIS_URL")
    admin = SyncRedis.from_url(url)
    before = admin.config_get("maxmemory") | admin.config_get("maxmemory-policy")
    admin.flushall()
    try:
        yield url, admin
    finally:
        admin.flushall()
        admin.config_set("maxmemory", before["maxmemory"])
        admin.config_set("maxmemory-policy", before["maxmemory-policy"])
        admin.close()


def fill(url: str, admin: SyncRedis, policy: str) -> tuple[Job | None, int, int, bool]:
    """Puts a waiting job in, then writes until memory is full three times over.

    Returns the job read back, its TTL, how many keys are left, and whether Redis refused a write."""
    # The policy is the chart's. The budget is 1 MiB over what Redis uses now, so the test is quick.
    used = int(admin.info("memory")["used_memory"])
    admin.config_set("maxmemory", used + 2**20)
    admin.config_set("maxmemory-policy", policy)

    async def scenario() -> tuple[Job | None, int, int, bool]:
        redis = Redis.from_url(url)
        store = JobStore(redis)
        job = Job(id="waits", status="waiting", client="alpha", incident_id="i1", question={})
        await store.put(job)
        refused = False
        for n in range(3 * 2**20 // 4096):
            try:
                await redis.set(f"litellm:reply:{n}", "x" * 4096, ex=3600)
            except OutOfMemoryError:
                refused = True
                break
        # Read from a new store, as another copy of the api would.
        kept = await JobStore(redis).get(job.id)
        ttl = await redis.ttl(f"opspilot:job:{job.id}")
        keys = await redis.dbsize()
        await redis.aclose()
        return kept, ttl, keys, refused

    return asyncio.run(scenario())


def test_the_state_redis_keeps_a_waiting_job_when_memory_is_full(real_redis):
    url, admin = real_redis
    kept, ttl, _, refused = fill(url, admin, flag(chart_redis("redis-state"), "--maxmemory-policy"))
    assert refused  # a full memory is an error to the writer, not a silent delete
    assert kept is not None and kept.status == "waiting"
    assert DAY - 60 < ttl <= DAY


def test_the_cache_policy_would_drop_it(real_redis):
    """Why jobs left the reply cache: under its policy the same pressure deletes the job."""
    url, admin = real_redis
    kept, _, keys, refused = fill(url, admin, flag(chart_redis("redis"), "--maxmemory-policy"))
    assert not refused
    assert kept is None
    assert keys < 3 * 2**20 // 4096  # most of what was written is gone


def test_a_full_state_redis_does_not_lose_a_new_job(real_redis):
    """noeviction refuses the write; the copy of the api keeps the job itself and still answers."""
    url, admin = real_redis
    fill(url, admin, "noeviction")

    async def scenario() -> Job | None:
        redis = Redis.from_url(url)
        store = JobStore(redis)
        await store.put(Job(id="late", client="alpha"))
        found = await store.get("late")
        await redis.aclose()
        return found

    found = asyncio.run(scenario())
    assert found is not None and found.client == "alpha"


def test_a_paused_investigation_outlives_redis(database):  # noqa: F811
    found = {}

    async def go(http):
        async with open_store() as store:
            main.app.state.store = store
            main.app.state.approvals = ApprovalStore(store.engine)
            redis = fakeredis.FakeAsyncRedis()
            main.app.state.jobs = JobStore(redis)
            main.app.state.background = background = jobs.Background()
            body = {"description": "payments-api is broken", "approval": True}
            address = (await http.post("/v1/investigations", json=body)).headers["location"]
            await asyncio.wait_for(asyncio.gather(*background.tasks), 60)
            await redis.flushall()  # a restart of Redis, or the end of the day's TTL
            main.app.state.jobs = JobStore(redis)  # a new copy of the api: nothing in memory
            found["waiting"] = (await http.get(address)).json()
            decided = await http.post(f"{address}/decision", json={"approve": True, "note": "go"})
            found["decided"] = decided.status_code
            await asyncio.wait_for(asyncio.gather(*background.tasks), 60)
            await redis.flushall()
            main.app.state.jobs = JobStore(redis)
            found["done"] = (await http.get(address)).json()
            again = await http.post(f"{address}/decision", json={"approve": False})
            found["again"] = again.status_code
            incident = found["done"]["report"]["incident_id"]
            found["saved"] = await store.load(incident, "anonymous")

    api(build(model()), FakeStore(), go)
    assert found["waiting"]["status"] == "waiting"
    assert "Roll back" in found["waiting"]["question"]["report"]
    assert found["decided"] == 202
    assert found["done"]["status"] == "done"
    assert "Approved by anonymous. go" in found["done"]["report"]["report"]
    assert found["saved"] is not None
    assert found["again"] == 409


class Stale(JobStore):
    """Every copy of the api read `waiting` before any of them wrote `running`."""

    def __init__(self) -> None:
        super().__init__(fakeredis.FakeAsyncRedis())
        self.first: dict[str, Job] = {}

    async def get(self, job_id: str) -> Job | None:
        found = await super().get(job_id)
        if found is not None and found.status == "waiting":
            self.first.setdefault(job_id, found)
        return self.first.get(job_id, found)


def test_two_decisions_at_once_resume_the_graph_once(database):  # noqa: F811
    resumed = []

    class Counting:
        def __init__(self, graph):
            self.graph = graph

        async def ainvoke(self, start, config):
            if not isinstance(start, dict):  # a Command: the graph resumes
                resumed.append(start)
            return await self.graph.ainvoke(start, config)

    async def go(http):
        async with open_store() as store:
            main.app.state.store = store
            main.app.state.approvals = ApprovalStore(store.engine)
            main.app.state.jobs = Stale()
            main.app.state.background = background = jobs.Background()
            body = {"description": "payments-api is broken", "approval": True}
            address = (await http.post("/v1/investigations", json=body)).headers["location"]
            await asyncio.wait_for(asyncio.gather(*background.tasks), 60)
            replies = await asyncio.gather(
                *(http.post(f"{address}/decision", json={"approve": n % 2 == 0}) for n in range(10))
            )
            await asyncio.wait_for(asyncio.gather(*background.tasks), 60)
            return sorted(r.status_code for r in replies)

    codes = api(Counting(build(model())), FakeStore(), go)
    assert codes == [202] + [409] * 9
    assert len(resumed) == 1


def test_only_one_claim_wins_in_the_database(database):  # noqa: F811
    async def scenario():
        async with open_store() as store:
            approvals = ApprovalStore(store.engine)
            await approvals.wait(
                Job(id="j", status="waiting", client="alpha", incident_id="i", question={})
            )
            wins = await asyncio.gather(*(approvals.claim("j", f"p{n}") for n in range(10)))
            return wins, await approvals.job("j")

    wins, job = asyncio.run(scenario())
    assert sorted(wins) == [False] * 9 + [True]
    assert job is not None and job.status == "running"


def test_a_wait_that_cannot_be_recorded_fails_the_job():
    class Down:
        async def wait(self, job):
            raise OSError("the database is down")

    async def go(http):
        main.app.state.jobs = jobs.JobStore()
        main.app.state.background = background = jobs.Background()
        body = {"description": "payments-api is broken", "approval": True}
        address = (await http.post("/v1/investigations", json=body)).headers["location"]
        await asyncio.wait_for(asyncio.gather(*background.tasks), 60)
        return (await http.get(address)).json()

    job = api(build(model()), FakeStore(), go, approvals=Down())
    # Not `waiting` in Redis alone, where nobody could be sure to find it again.
    assert (job["status"], job["error"]) == ("failed", "OSError")
