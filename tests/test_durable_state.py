"""Jobs, share claims and rate limits live on a Redis that does not evict them.

LiteLLM's reply cache is a different Redis. Pressure there, or a restart of that Redis, must not
drop a job that is waiting for approval.
"""

import asyncio
import time
from pathlib import Path

import fakeredis
import numpy as np

from app import auth
from app.jobs import DAY, Job, JobStore
from app.share_redis import ENTRIES, RedisShare, Saved


class Lru:
    """Stands in for a Redis with allkeys-lru: only the last few keys survive."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.data: dict[str, str] = {}
        self.seen: list[str] = []

    def _touch(self, key: str) -> None:
        if key in self.seen:
            self.seen.remove(key)
        self.seen.append(key)
        while len(self.seen) > self.limit:
            del self.data[self.seen.pop(0)]

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.data[key] = value
        self._touch(key)

    async def get(self, key: str) -> str | None:
        if key not in self.data:
            return None
        self._touch(key)
        return self.data[key]

    async def flushall(self) -> None:
        self.data.clear()
        self.seen.clear()


def test_the_chart_keeps_jobs_off_the_reply_cache():
    platform = Path("deploy/helm/opspilot/templates/platform.yaml").read_text(encoding="utf-8")
    cache, state = platform.split("name: redis-state", 1)
    assert "allkeys-lru" in cache and "noeviction" not in cache
    assert "noeviction" in state and "allkeys-lru" not in state
    app = Path("deploy/helm/opspilot/templates/app.yaml").read_text(encoding="utf-8")
    assert "@redis-state:6379" in app
    assert "name: REDIS_HOST, value: redis" in platform
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    assert "redis-state:6379" in compose and "noeviction" in compose and "allkeys-lru" in compose


def test_a_waiting_job_survives_cache_pressure_and_a_cache_restart():
    async def scenario():
        state, cache = fakeredis.FakeAsyncRedis(), fakeredis.FakeAsyncRedis()
        lru = Lru(3)
        job = Job(id="keep", status="waiting", client="alpha", incident_id="i1", question={})
        await JobStore(state).put(job)
        await lru.set(f"opspilot:job:{job.id}", job.model_dump_json())
        for n in range(3):
            await cache.set(f"litellm:{n}", "reply")
            await lru.set(f"litellm:{n}", "reply")
        await auth.Window().count(state, "alpha", 1)
        share = RedisShare(state, 60, lambda result: True, str, str, lambda *args: None)
        await share.save(Saved("s1", "payment", np.zeros(1, dtype=np.float32), time.time() + 30))
        evicted = await lru.get(f"opspilot:job:{job.id}")
        await cache.flushall()
        kept = await JobStore(state).get(job.id)
        rate = await state.ttl("opspilot:rate:alpha:1")
        return (
            kept.status if kept else None,
            await state.ttl(f"opspilot:job:{job.id}"),
            rate,
            bool(await state.hexists(ENTRIES, "s1")),
            await cache.dbsize(),
            evicted,
        )

    status, job_ttl, rate_ttl, shared, cache_keys, evicted = asyncio.run(scenario())
    assert status == "waiting"
    assert job_ttl > 23 * 3600
    assert job_ttl <= DAY
    assert 0 < rate_ttl <= 120
    assert shared
    assert cache_keys == 0
    assert evicted is None
