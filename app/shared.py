"""One investigation for everyone who reports the same problem.

The first caller starts the work. Callers with the same complaint, while it runs and for a while
after, get its result instead of starting their own. Kept in memory, and in Redis as well when there
is one (app/share_redis.py), for other copies of the api and for after a restart.
"""

import asyncio
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import cache, partial
from typing import Any

import numpy as np
from fastembed import TextEmbedding

from app.settings import get_settings
from app.share_redis import RedisShare

log = logging.getLogger(__name__)

# The runbook model only knows English, and people complain in their own language.
MODEL = get_settings().duplicate_model
# Set from eval/duplicates.py: no two different complaints there are this close.
THRESHOLD = get_settings().duplicate_threshold

model_lock = threading.Lock()


@cache
def model() -> TextEmbedding:
    return TextEmbedding(MODEL)


def embed(texts: list[str]) -> list[np.ndarray]:
    with model_lock:  # a burst must not load the model many times over
        return [v / np.linalg.norm(v) for v in model().embed(texts)]


def embed_or_nothing(text: str) -> np.ndarray:
    """Without the model only identical complaints are shared, but people still get answers."""
    try:
        return embed([text])[0]
    except Exception:
        log.exception("cannot compare complaints by meaning")
        return np.zeros(1)


def similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float(a @ b) if a.shape == b.shape else 0.0


def normalize(text: str) -> str:
    return " ".join(re.findall(r"[\w-]+", text.casefold()))


def same_names(a: str, b: str) -> bool:
    """`payments-api` and `catalog-api`, or node-1 and node-2, are never the same problem."""
    names = [set(re.findall(r"\w*\d[\w-]*|\w+(?:-\w+)+", normalize(t))) for t in (a, b)]
    return names[0] == names[1]


def closest(entries: list[Any], text: str, vector: np.ndarray) -> Any:
    """The entry about the same problem, if there is one."""
    for entry in entries:
        if entry.text == text:
            return entry
    scored = [(similarity(e.vector, vector), e) for e in entries if same_names(e.text, text)]
    score, best = max(scored, key=lambda pair: pair[0], default=(0.0, None))
    return best if score >= THRESHOLD else None


@dataclass
class Entry[T]:
    text: str
    vector: np.ndarray
    # The result, and for how many seconds it may be shared
    task: asyncio.Task[tuple[T, float]]
    expires: float
    callers: int = 1
    # Whose work it is: the API-key client (app/auth.py). Work is never shared across clients.
    scope: str = ""


@dataclass
class SharedWork[T]:
    seconds: float
    keep: Callable[[T], bool] = lambda result: True
    entries: list[Entry[T]] = field(default_factory=list)
    limit: int = 200
    redis: RedisShare[T] | None = None

    async def run(
        self, text: str, work: Callable[[], Awaitable[T]], scope: str = ""
    ) -> tuple[T, int]:
        """The result, and how many callers have shared it so far.

        Only callers with the same `scope` share: one client never gets another client's result.
        """
        key = normalize(text)
        entry = self.find(key, scope=scope)
        if entry is None:
            vector = await asyncio.to_thread(embed_or_nothing, key)
            # From here to the append nothing awaits, so two callers cannot both start the work.
            entry = self.find(key, vector, scope)
            if entry is None:
                entry = Entry(
                    key,
                    vector,
                    asyncio.create_task(self.start(key, vector, work, scope)),
                    time.monotonic() + self.seconds,
                    scope=scope,
                )
                self.entries = [*self.entries[-self.limit + 1 :], entry]
                entry.task.add_done_callback(partial(self.finished, entry))
            else:
                entry.callers += 1
        else:
            entry.callers += 1
        # A caller who hangs up must not cancel the work that others are waiting for.
        result, _ = await asyncio.shield(entry.task)
        return result, entry.callers

    async def start(
        self, key: str, vector: np.ndarray, work: Callable[[], Awaitable[T]], scope: str = ""
    ) -> tuple[T, float]:
        if self.redis:
            return await self.redis.scoped(scope).run(key, vector, work)
        result = await work()
        return result, self.seconds if self.keep(result) else 0

    def find(self, key: str, vector: np.ndarray | None = None, scope: str = "") -> Entry[T] | None:
        now = time.monotonic()
        # A running entry never expires, or a slow investigation would be started twice.
        self.entries = [e for e in self.entries if e.expires > now or not e.task.done()]
        mine = [e for e in self.entries if e.scope == scope]
        if vector is None:
            return next((e for e in mine if e.text == key), None)
        found: Entry[T] | None = closest(mine, key, vector)
        return found

    def finished(self, entry: Entry[T], task: asyncio.Task[tuple[T, float]]) -> None:
        if task.cancelled() or task.exception() or task.result()[1] <= 0:
            self.entries = [e for e in self.entries if e is not entry]
        else:
            entry.expires = time.monotonic() + task.result()[1]
