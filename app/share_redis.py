"""Shares work between copies of the api, and keeps it through a restart.

Redis holds one entry per piece of work: its text and vector, and its result once there is one.
Redis being down costs only the sharing between copies: each copy still shares on its own.
"""

import asyncio
import base64
import copy
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import numpy as np
from redis.asyncio import Redis
from redis.exceptions import RedisError

log = logging.getLogger(__name__)

ENTRIES, LOCK = "opspilot:shared", "opspilot:shared:lock"
# A copy that dies while working stops renewing its claim, and another takes over.
CLAIM_SECONDS = 30.0
LIMIT = 200


@dataclass
class Saved:
    id: str
    text: str
    vector: np.ndarray
    expires: float
    result: str | None = None

    def dump(self) -> str:
        vector = base64.b64encode(self.vector.astype(np.float32).tobytes()).decode()
        return json.dumps([self.text, vector, self.expires, self.result])


def load(key: bytes, value: bytes) -> Saved:
    text, vector, expires, result = json.loads(value)
    numbers = np.frombuffer(base64.b64decode(vector), np.float32)
    return Saved(key.decode(), text, numbers, expires, result)


class RedisShare[T]:
    def __init__(
        self,
        redis: Redis,
        seconds: float,
        keep: Callable[[T], bool],
        dump: Callable[[T], str],
        load: Callable[[str], T],
        closest: Callable[[list[Any], str, np.ndarray], Saved | None],
    ):
        self.redis, self.seconds, self.keep = redis, seconds, keep
        self.dump_result, self.load_result, self.closest = dump, load, closest
        self.entries_key, self.lock_key = ENTRIES, LOCK

    def scoped(self, scope: str) -> "RedisShare[T]":
        """The same share with its own entries and lock for one API-key client."""
        if not scope:
            return self
        other = copy.copy(self)
        other.entries_key = f"{ENTRIES}:by-client:{scope}"
        other.lock_key = f"{LOCK}:by-client:{scope}"
        return other

    async def run(
        self, text: str, vector: np.ndarray, work: Callable[[], Awaitable[T]]
    ) -> tuple[T, float]:
        """The result, and for how many more seconds it may be shared."""
        mine = Saved(uuid4().hex, text, vector, 0)
        while True:
            try:
                entry = await self.find(mine) or await self.claim(mine)
            except RedisError:
                log.exception("cannot share through Redis")
                return await work(), self.seconds
            if entry is mine:
                return await self.work(mine, work)
            if entry.result is not None:
                try:
                    return self.load_result(entry.result), entry.expires - time.time()
                except ValueError:  # saved by another version of the program
                    return await work(), self.seconds
            await asyncio.sleep(0.5)

    async def entries(self) -> list[Saved]:
        found = await self.redis.hgetall(self.entries_key)
        return [load(k, v) for k, v in found.items()]  # type: ignore[arg-type]

    async def find(self, like: Saved) -> Saved | None:
        current = [e for e in await self.entries() if e.expires > time.time()]
        return self.closest(current, like.text, like.vector)

    async def claim(self, mine: Saved) -> Saved:
        """Looks again under a lock, so that two copies cannot both start the work."""
        async with self.redis.lock(self.lock_key, timeout=10, blocking_timeout=10):
            if found := await self.find(mine):
                return found
            saved = sorted(await self.entries(), key=lambda e: e.expires)
            old = [e.id for e in saved if e.expires <= time.time()] or [
                e.id for e in saved[: len(saved) - LIMIT + 1]
            ]
            if old:
                await self.redis.hdel(self.entries_key, *old)
            mine.expires = time.time() + CLAIM_SECONDS
            await self.save(mine)
            return mine

    async def save(self, entry: Saved) -> None:
        await self.redis.hset(self.entries_key, entry.id, entry.dump())

    async def renew(self, mine: Saved) -> None:
        while True:
            await asyncio.sleep(CLAIM_SECONDS / 3)
            mine.expires = time.time() + CLAIM_SECONDS
            try:
                await self.save(mine)
            except RedisError:
                log.warning("cannot renew a claim in Redis")

    async def work(self, mine: Saved, work: Callable[[], Awaitable[T]]) -> tuple[T, float]:
        renewing = asyncio.create_task(self.renew(mine))
        finished = False
        try:
            result = await work()
            finished = self.keep(result)
            mine.result = self.dump_result(result) if finished else None
        finally:
            renewing.cancel()
            await asyncio.wait([renewing])
            try:
                if finished:
                    mine.expires = time.time() + self.seconds
                    await self.save(mine)
                else:
                    await self.redis.hdel(self.entries_key, mine.id)
            except RedisError:
                log.exception("cannot save shared work in Redis")
        return result, self.seconds if finished else 0
