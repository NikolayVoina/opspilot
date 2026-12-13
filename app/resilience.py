"""Retries with backoff, and a rate limit."""

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable


class CallFailed(Exception):
    """Every attempt failed."""


async def call_with_retry[T](
    call: Callable[[], Awaitable[T]],
    *,
    timeout: float,
    on_error: Callable[[int, str], None],
    attempts: int = 3,
    base_delay: float = 0.5,
) -> T:
    error = ""
    for attempt in range(1, attempts + 1):
        try:
            return await asyncio.wait_for(call(), timeout)
        except Exception as e:  # noqa: BLE001 - any failure of a tool must not stop the incident
            error = f"timed out after {timeout}s" if isinstance(e, TimeoutError) else str(e)
            error = error or type(e).__name__
            on_error(attempt, error)
        if attempt < attempts:
            await asyncio.sleep(base_delay * 2 ** (attempt - 1))
    raise CallFailed(error)


class RateLimiter:
    """At most `calls` per `period` seconds; extra callers wait their turn."""

    def __init__(self, calls: int, period: float = 60):
        self.calls, self.period = calls, period
        self.started: deque[float] = deque()
        self.lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self.lock:
            if len(self.started) >= self.calls:
                await asyncio.sleep(max(0, self.started.popleft() + self.period - time.monotonic()))
            self.started.append(time.monotonic())
