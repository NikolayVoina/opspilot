"""Investigations that run in the background.

An investigation takes up to a minute, longer than a load balancer or a phone on a train will hold
a connection open. So the client starts one and gets 202 and an address at once, then asks that
address until the status is `done` (or `failed`). Jobs are kept in Redis for a day, so any copy of
the api can answer about any job; without Redis, in this copy's memory.
"""

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field
from redis.exceptions import RedisError

DAY = 24 * 3600
Status = Literal["running", "waiting", "done", "failed"]


class Job(BaseModel):
    id: str
    status: Status = "running"
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # When the job last changed: a running job that has not changed for long was lost.
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # Filled in when done: the same report that POST /v1/incident returns.
    report: dict[str, Any] | None = None
    error: str | None = None
    # While `waiting`: what a person is asked to approve, and the incident that waits for it.
    incident_id: str | None = None
    question: dict[str, Any] | None = None
    # The API-key client that started it. Another client's key is told the job does not exist.
    client: str = ""


class JobStore:
    def __init__(self, redis: Any = None) -> None:
        self.redis = redis
        self.local: dict[str, str] = {}

    async def put(self, job: Job) -> None:
        data = job.model_copy(update={"updated_at": datetime.now(UTC)}).model_dump_json()
        if self.redis is not None:
            try:
                await self.redis.set(f"opspilot:job:{job.id}", data, ex=DAY)
                return
            except RedisError:
                pass  # keep it here at least; this copy can still answer for it
        self.local[job.id] = data

    async def get(self, job_id: str) -> Job | None:
        data: str | bytes | None = self.local.get(job_id)
        if data is None and self.redis is not None:
            try:
                data = await self.redis.get(f"opspilot:job:{job_id}")
            except RedisError:
                data = None
        return Job.model_validate_json(data) if data else None


class Background:
    """Holds the running tasks: asyncio keeps only weak references, so an unheld task can vanish."""

    def __init__(self) -> None:
        self.tasks: set[asyncio.Task[None]] = set()

    def start(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
