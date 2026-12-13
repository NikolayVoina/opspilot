"""Cold storage: a copy of every finished incident in DynamoDB, which outlives the server.

PostgreSQL is the hot storage. A row there stays marked as not archived until its copy is made, so
an outage of DynamoDB delays copies but loses none.
"""

import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config

from app import telemetry
from app.incidents import IncidentStore, utc
from app.settings import get_settings

log = logging.getLogger(__name__)
MONTHS_BACK = 24


def previous(month: str) -> str:
    year, number = map(int, month.split("-"))
    return f"{year - 1}-12" if number == 1 else f"{year}-{number - 1:02}"


class Archive:
    def __init__(self, table: Any):
        self.table = table

    def save(
        self,
        incident_id: str,
        created_at: datetime,
        description: str,
        report: dict[str, Any],
        client: str = "",
    ) -> None:
        """Saving the same incident twice does no harm."""
        created = utc(created_at).isoformat(timespec="microseconds")
        self.table.put_item(
            Item={
                "incident_id": incident_id,
                "created_at": created,
                # The index `newest` sorts each month by this; the id makes every value different.
                "month": created[:7],
                "place": f"{created} {incident_id}",
                "description": description,
                "report": json.dumps(report, ensure_ascii=False),
                # The index `for_client` lists one API-key client's incidents and not another's.
                "client": client,
            }
        )

    def _item(self, incident_id: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"incident_id": incident_id}).get("Item")
        return item if isinstance(item, dict) else None

    def read(self, incident_id: str) -> tuple[dict[str, Any], str] | None:
        """The report, and the API-key client it belongs to. None when the archive has no such id."""
        item = self._item(incident_id)
        if not item:
            return None
        return json.loads(item["report"]), item.get("client", "")

    def load(self, incident_id: str, client: str | None = None) -> dict[str, Any] | None:
        found = self.read(incident_id)
        if found is None:
            return None
        report, owner = found
        if client is not None and owner != client:
            return None
        return report

    def newest(
        self, limit: int, before: str | None = None, client: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One page, and the cursor of the next page if there may be one.

        `client` set: that API-key client's incidents, from the `for_client` index. None: every
        incident, month by month, for `python -m app.restore`.
        """
        if client is not None:
            return self._for_client(limit, before, client)
        before = before or f"{datetime.now(UTC).isoformat(timespec='microseconds')} ~"
        month = before[:7]
        found: list[dict[str, Any]] = []
        datetime.strptime(month, "%Y-%m")  # ValueError when the cursor is not one of ours
        for _ in range(MONTHS_BACK):
            found += self.table.query(
                IndexName="newest",
                KeyConditionExpression=Key("month").eq(month) & Key("place").lt(before),
                ScanIndexForward=False,
                Limit=limit - len(found),
            )["Items"]
            if len(found) >= limit:
                return found, found[-1]["place"]
            month = previous(month)
        return found, None

    def _for_client(
        self, limit: int, before: str | None, client: str
    ) -> tuple[list[dict[str, Any]], str | None]:
        before = before or f"{datetime.now(UTC).isoformat(timespec='microseconds')} ~"
        found = self.table.query(
            IndexName="for_client",
            KeyConditionExpression=Key("client").eq(client) & Key("place").lt(before),
            ScanIndexForward=False,
            Limit=limit,
        )["Items"]
        return found, (found[-1]["place"] if len(found) >= limit else None)


def open_archive() -> Archive | None:
    name = get_settings().incident_table
    if not name:
        return None
    config = Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 2})
    return Archive(boto3.resource("dynamodb", config=config).Table(name))


def note_unarchived_age(oldest: datetime | None) -> None:
    """How long the oldest not-yet-copied incident has waited. Zero when the queue is clear."""
    if oldest is None:
        telemetry.UNARCHIVED_AGE.set(0)
        return
    telemetry.UNARCHIVED_AGE.set(max(0.0, (datetime.now(UTC) - utc(oldest)).total_seconds()))


async def copy_waiting(store: IncidentStore, archive: Archive) -> None:
    """Copies each waiting row on its own. One that fails stays uncopied and does not hold the rest."""
    oldest_failed: datetime | None = None
    for row in await store.not_archived():
        try:
            await asyncio.to_thread(
                archive.save, row.id, row.created_at, row.description, row.report, row.client
            )
        except Exception:
            # One row failing must not stop the rows behind it.
            log.exception("cannot copy incident %s to DynamoDB", row.id)
            if oldest_failed is None:
                oldest_failed = row.created_at
            continue
        await store.mark_archived(row.id)
    note_unarchived_age(oldest_failed)


async def shutdown_copying(
    task: asyncio.Task[None], store: IncidentStore, archive: Archive
) -> None:
    """Stops the periodic copy and runs it once more, so a shutdown does not drop the last rows."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    try:
        await copy_waiting(store, archive)
    except Exception:
        # Shutting down must still finish if the last copy fails.
        log.exception("final archive copy failed")


async def keep_copying(store: IncidentStore, archive: Archive, seconds: float = 60) -> None:
    """Copies as soon as something is saved, and tries again later if that failed."""
    while True:
        store.saved.clear()
        try:
            await copy_waiting(store, archive)
        except Exception:
            log.exception("cannot copy incidents to DynamoDB, will try again")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(store.saved.wait(), seconds)
