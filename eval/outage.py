"""python -m eval.outage [URL] [USERS] [SECONDS]: many people report one outage at once.

Calls the real model, but only for the few reports that are not shared. The key is read from
OPSPILOT_API_KEY; give that client a limit that fits the test, or it gets 429 after its limit.
"""

import asyncio
import json
import sys
import time
from collections import Counter
from typing import Any

import httpx

from app.settings import get_settings

PHRASES = [
    "почему оплата не работает",
    "Почему оплата не работает???",
    "оплата не работает",
    "оплата не проходит",
    "не могу оплатить заказ",
    "payment doesn't work",
]


async def outage(url: str, users: int, seconds: float) -> dict[str, Any]:
    results: list[tuple[float, str]] = []
    limits = httpx.Limits(max_connections=None)
    secret = get_settings().opspilot_api_key
    headers = {"Authorization": f"Bearer {secret.get_secret_value() if secret else ''}"}
    async with httpx.AsyncClient(base_url=url, timeout=300, limits=limits, headers=headers) as http:

        async def user(n: int) -> None:
            await asyncio.sleep(seconds * n / users)
            started = time.monotonic()
            try:
                body = {"description": PHRASES[n % len(PHRASES)]}
                response = await http.post("/v1/incident", json=body)
                response.raise_for_status()
                result = response.json()["incident_id"]
            except httpx.HTTPError as e:
                result = f"failed: {type(e).__name__}"
            results.append((time.monotonic() - started, result))

        await asyncio.gather(*(user(n) for n in range(users)))
    waits = sorted(wait for wait, _ in results)
    ids = Counter(result for _, result in results)
    return {
        "users": users,
        "investigations": sum(not i.startswith("failed") for i in ids),
        "failed": {i: n for i, n in ids.items() if i.startswith("failed")},
        "users_per_investigation": [n for i, n in ids.most_common() if not i.startswith("failed")],
        "seconds_median": round(waits[len(waits) // 2], 2),
        "seconds_p95": round(waits[int(len(waits) * 0.95)], 2),
        "seconds_max": round(waits[-1], 2),
    }


if __name__ == "__main__":
    args = sys.argv[1:] + ["http://localhost:8000", "1000", "60"][len(sys.argv) - 1 :]
    print(json.dumps(asyncio.run(outage(args[0], int(args[1]), float(args[2]))), indent=2))
