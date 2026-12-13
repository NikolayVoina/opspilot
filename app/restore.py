"""Fills the hot storage of a new server from the archive: python -m app.restore

A new server starts with an empty PostgreSQL. Single reports are still found in DynamoDB, but the
list of recent incidents is empty until this has run. Running it twice does no harm.
"""

import argparse
import asyncio
from datetime import datetime

from app.archive import Archive, open_archive
from app.incidents import IncidentStore, open_store

PAGE = 100


async def restore(store: IncidentStore, archive: Archive, limit: int) -> tuple[int, int]:
    """The newest `limit` incidents. Returns how many were put back and how many were here already."""
    restored = present = 0
    cursor: str | None = None
    while restored + present < limit:
        page = min(PAGE, limit - restored - present)
        items, cursor = await asyncio.to_thread(archive.newest, page, cursor)
        for item in items:
            # The index that sorts by time does not carry the report itself.
            found = await asyncio.to_thread(archive.read, item["incident_id"])
            if found is None:
                continue
            report, client = found
            created_at = datetime.fromisoformat(item["created_at"])
            if await store.restore(
                item["incident_id"], created_at, item["description"], report, client=client
            ):
                restored += 1
            else:
                present += 1
        if cursor is None:
            break
    return restored, present


async def main(limit: int) -> None:
    archive = open_archive()
    if archive is None:
        raise SystemExit("INCIDENT_TABLE is not set, so there is no archive to read")
    async with open_store() as store:
        restored, present = await restore(store, archive, limit)
    print(f"restored {restored}, already here {present}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limit", type=int, default=1000, help="how many of the newest incidents")
    asyncio.run(main(parser.parse_args().limit))
