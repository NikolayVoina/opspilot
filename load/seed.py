"""Fills the incident list before a load test: docker compose exec -T api python - < load/seed.py"""

import asyncio
from datetime import UTC, datetime, timedelta

from app.auth import ANONYMOUS, auth_off
from app.incidents import open_store
from app.settings import get_settings

COUNT = 200


def owner() -> str:
    """The client GET /v1/incidents will keep. Another client's rows are not in that list."""
    if auth_off():
        return ANONYMOUS.name
    keys = get_settings().api_keys
    if "k6" in keys:
        return "k6"
    return next(iter(keys), "")


async def main() -> None:
    now = datetime.now(UTC)
    report = {"route": "both", "report": "Restart the pod [1].", "sources": [], "steps": []}
    client = owner()
    async with open_store() as store:
        for n in range(COUNT):
            incident_id = f"load{n:04}"
            saved = {"incident_id": incident_id, **report}
            await store.restore(
                incident_id, now - timedelta(minutes=n), f"load test {n}", saved, client=client
            )
    print(f"{COUNT} incidents are in the list")


asyncio.run(main())
