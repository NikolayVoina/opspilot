"""Fills the incident list before a load test: docker compose exec -T api python - < load/seed.py"""

import asyncio
from datetime import UTC, datetime, timedelta

from app.incidents import open_store

COUNT = 200


async def main() -> None:
    now = datetime.now(UTC)
    report = {"route": "both", "report": "Restart the pod [1].", "sources": [], "steps": []}
    async with open_store() as store:
        for n in range(COUNT):
            incident_id = f"load{n:04}"
            saved = {"incident_id": incident_id, **report}
            await store.restore(incident_id, now - timedelta(minutes=n), f"load test {n}", saved)
    print(f"{COUNT} incidents are in the list")


asyncio.run(main())
