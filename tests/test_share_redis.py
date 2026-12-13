"""Several SharedWork objects over one Redis stand for several copies of the api."""

import asyncio
import os
from types import SimpleNamespace

import fakeredis
import numpy as np
import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as NoRedis

from app import share_redis
from app.main import count_caller
from app.share_redis import RedisShare
from app.shared import SharedWork, closest
from tests.test_shared import Work, fakes  # noqa: F401


def run(scenario):
    """Real Redis in CI, an imitation elsewhere."""

    async def go():
        url = os.environ.get("TEST_REDIS_URL")
        redis = Redis.from_url(url) if url else fakeredis.FakeAsyncRedis()
        await redis.flushall()
        try:
            return await scenario(redis)
        finally:
            await redis.aclose()

    return asyncio.run(go())


def copy_of_the_api(redis, seconds=60, keep=lambda r: True, load=str):
    share = RedisShare(redis, seconds, keep, str, load, closest)
    return SharedWork(seconds, keep=keep, redis=share)


def test_copies_share_one_run():
    async def scenario(redis):
        copies, work = [copy_of_the_api(redis) for _ in range(3)], Work(seconds=0.2)
        texts = ["payment down", "payment is broken"]
        results = await asyncio.gather(*(copies[n % 3].run(texts[n % 2], work) for n in range(300)))
        return {r for r, _ in results}, work.runs

    assert run(scenario) == ({"report 1"}, 1)


def test_copies_share_only_inside_one_client():
    async def scenario(redis):
        copies, a, b = [copy_of_the_api(redis) for _ in range(2)], Work(seconds=0.2), Work()
        await asyncio.gather(
            copies[0].run("payment down", a, scope="team-a"),
            copies[1].run("payment is broken", a, scope="team-a"),
            copies[1].run("payment down", b, scope="team-b"),
        )
        return a.runs, b.runs

    assert run(scenario) == (1, 1)


def test_a_result_survives_a_restart():
    async def scenario(redis):
        work = Work()
        await copy_of_the_api(redis).run("payment", work)
        again = await copy_of_the_api(redis).run("no payment", work)
        return again[0], work.runs

    assert run(scenario) == ("report 1", 1)


def test_a_result_is_forgotten_everywhere_on_time():
    async def scenario(redis):
        work, second = Work(seconds=0), copy_of_the_api(redis, seconds=0.6)
        await copy_of_the_api(redis, seconds=0.6).run("payment", work)
        await asyncio.sleep(0.3)
        await second.run("payment", work)  # taken over with the time that was left
        before = work.runs
        await asyncio.sleep(0.4)
        await second.run("payment", work)
        return before, work.runs

    assert run(scenario) == (1, 2)


def test_another_copy_takes_over_from_a_dead_one(monkeypatch):
    monkeypatch.setattr(share_redis, "CLAIM_SECONDS", 0.5)

    async def scenario(redis):
        share = copy_of_the_api(redis).redis
        await share.claim(share_redis.Saved("dead", "payment", np.zeros(1), 0))
        return (await copy_of_the_api(redis).run("payment", Work()))[0]

    assert run(scenario) == "report 1"


def test_a_slow_run_keeps_its_claim(monkeypatch):
    monkeypatch.setattr(share_redis, "CLAIM_SECONDS", 0.6)

    async def scenario(redis):
        work = Work(seconds=1.5)
        await asyncio.gather(*(copy_of_the_api(redis).run("payment", work) for _ in range(2)))
        return work.runs

    assert run(scenario) == 1


def test_failed_and_unwanted_results_are_not_kept():
    async def scenario(redis):
        with pytest.raises(ValueError):
            await copy_of_the_api(redis).run("payment", Work(error=ValueError()))
        await copy_of_the_api(redis, keep=lambda r: False).run("payment", Work())
        return await redis.hlen(share_redis.ENTRIES)

    assert run(scenario) == 0


def test_a_result_of_another_version_is_ignored():
    def refuse(text):
        raise ValueError

    async def scenario(redis):
        work = Work()
        await copy_of_the_api(redis).run("payment", work)
        await copy_of_the_api(redis, load=refuse).run("payment", work)
        return work.runs

    assert run(scenario) == 2


def test_it_works_without_redis():
    async def broken(*args, **kwargs):
        raise NoRedis

    redis = SimpleNamespace(hgetall=broken, incr=broken)

    async def scenario():
        api, work = copy_of_the_api(redis), Work()
        await asyncio.gather(*(api.run("payment", work) for _ in range(100)))
        return work.runs, await count_caller(redis, "i1", 7)

    assert asyncio.run(scenario()) == (1, 7)


def test_callers_are_counted_across_copies():
    async def scenario(redis):
        return [await count_caller(redis, "i1", 1) for _ in range(3)]

    assert run(scenario) == [1, 2, 3]
