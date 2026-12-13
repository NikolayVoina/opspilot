"""Who is calling, and how often they may.

Each client has its own API key, sent as `Authorization: Bearer <key>` or `X-API-Key: <key>`. The
server keeps only a SHA-256 hash of each key, so a leaked config does not leak the keys. A client
also has a limit of requests per minute, counted in Redis so that every copy of the api shares it.

    API_KEYS='{"demo": {"sha256": "<hash>", "per_minute": 30}}'
    python -m app.auth new demo        # prints a new key and the line to put in API_KEYS

`OPSPILOT_AUTH=off` turns all of this off, for a laptop and for tests only.
"""

import hashlib
import hmac
import json
import secrets
import sys
import time
from dataclasses import dataclass
from functools import cache
from typing import Any

from fastapi import HTTPException, Request
from redis.exceptions import RedisError

from app import telemetry
from app.settings import get_settings


@dataclass(frozen=True)
class Client:
    name: str
    per_minute: int


ANONYMOUS = Client("anonymous", per_minute=0)  # when auth is off; 0 means no limit


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@cache
def clients() -> dict[str, Client]:
    """Hash of the key -> client. Read once; a new key needs a restart, as any config change does."""
    keys = get_settings().api_keys
    return {key.sha256: Client(name, key.per_minute) for name, key in keys.items()}


def auth_off() -> bool:
    return get_settings().opspilot_auth == "off"


def presented_key(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.headers.get("x-api-key")


def identify(key: str | None) -> Client | None:
    if not key:
        return None
    wanted = digest(key)
    # Compared in constant time, so the answer's timing does not tell how much of a hash matched.
    for known, client in clients().items():
        if hmac.compare_digest(known, wanted):
            return client
    return None


class Window:
    """Requests per client in the current minute: in Redis when there is one, else in memory."""

    def __init__(self) -> None:
        self.local: dict[tuple[str, int], int] = {}

    async def count(self, redis: Any, client: str, minute: int) -> int:
        if redis is not None:
            key = f"opspilot:rate:{client}:{minute}"
            try:
                count = await redis.incr(key)
                await redis.expire(key, 120)
                return int(count)
            except RedisError:
                pass  # a Redis outage should not lock every client out
        self.local = {k: v for k, v in self.local.items() if k[1] >= minute - 1}
        self.local[(client, minute)] = self.local.get((client, minute), 0) + 1
        return self.local[(client, minute)]


WINDOW = Window()


async def caller(request: Request) -> Client:
    """FastAPI dependency: 401 without a known key, 429 past the client's limit."""
    if auth_off():
        request.state.client = ANONYMOUS.name
        return ANONYMOUS
    client = identify(presented_key(request))
    if client is None:
        telemetry.REJECTED.labels(reason="no_key").inc()
        raise HTTPException(401, "a valid API key is required", {"WWW-Authenticate": "Bearer"})
    now = time.time()
    minute = int(now // 60)
    redis = getattr(request.app.state, "redis", None)
    if client.per_minute and await WINDOW.count(redis, client.name, minute) > client.per_minute:
        telemetry.REJECTED.labels(reason="rate_limit").inc()
        wait = str(60 - int(now % 60))
        raise HTTPException(
            429, f"limit of {client.per_minute} requests a minute", {"Retry-After": wait}
        )
    request.state.client = client.name
    return client


if __name__ == "__main__" and sys.argv[1:2] == ["new"]:
    name = sys.argv[2]
    key = f"op-{secrets.token_urlsafe(32)}"
    print(f"key (give it to {name}, it is not shown again): {key}")
    print(json.dumps({name: {"sha256": digest(key), "per_minute": 60}}))
