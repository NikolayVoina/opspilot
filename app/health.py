"""Is the api alive, and is it ready for traffic?

Kubernetes asks two different questions. Liveness: is the process stuck? If so, restart it. That
check must not touch other services, or a database outage would restart every copy of the api for
nothing. Readiness: can this copy answer now? If not, send traffic elsewhere until it can. That
check does look at what an answer needs: the database, the runbook search, the model gateway, and
Redis when there is one.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from sqlalchemy import text

from app.rag import client as weaviate_client
from app.settings import get_settings

Check = Callable[[], Awaitable[None]]
TIMEOUT = 2.0  # seconds per check; a probe that hangs is worse than one that says no


def database(store: Any) -> Check:
    async def check() -> None:
        async with store.engine.connect() as db:
            await db.execute(text("SELECT 1"))

    return check


def runbooks() -> Check:
    async def check() -> None:
        ready = await asyncio.to_thread(lambda: weaviate_client().is_ready())
        if not ready:
            raise RuntimeError("Weaviate is not ready")

    return check


def gateway() -> Check:
    async def check() -> None:
        base = get_settings().litellm_base_url
        async with httpx.AsyncClient(timeout=TIMEOUT) as http:
            (await http.get(f"{base}/health/liveliness")).raise_for_status()

    return check


def shared_cache(redis: Any) -> Check:
    async def check() -> None:
        await redis.ping()

    return check


async def run_checks(checks: dict[str, Check]) -> dict[str, str]:
    """All at once, each with its own time limit: "ok", or what went wrong."""

    async def one(check: Check) -> str:
        try:
            await asyncio.wait_for(check(), TIMEOUT)
            return "ok"
        except TimeoutError:
            return f"no answer in {TIMEOUT:g} s"
        except Exception as e:  # noqa: BLE001 - any failure means not ready, and says why
            return type(e).__name__

    results = await asyncio.gather(*(one(c) for c in checks.values()))
    return dict(zip(checks, results, strict=True))
