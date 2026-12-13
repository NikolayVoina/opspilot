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


# Rows read from the database at a time. A pass reads page after page until the queue ends.
PAGE = 50


async def note_queue(store: IncidentStore) -> None:
    """How many incidents wait for the archive, and how long the oldest has waited."""
    try:
        count, oldest = await store.unarchived()
    except Exception:
        # The database is down: the numbers stay as they were, and /readyz says what is wrong.
        log.exception("cannot count the incidents that wait for the archive")
        return
    telemetry.UNARCHIVED.set(count)
    age = (datetime.now(UTC) - utc(oldest)).total_seconds() if oldest is not None else 0.0
    telemetry.UNARCHIVED_AGE.set(max(0.0, age))


async def copy_waiting(store: IncidentStore, archive: Archive) -> None:
    """One pass over the whole queue, oldest first, one row at a time.

    A row that fails stays where it is, is counted, and is tried again on the next pass. It holds
    back neither the rows after it on its page nor the pages after that, however many fail."""
    after: tuple[datetime, str] | None = None
    while True:
        rows = await store.not_archived(PAGE, after)
        for row in rows:
            try:
                await asyncio.to_thread(
                    archive.save, row.id, row.created_at, row.description, row.report, row.client
                )
            except Exception:
                telemetry.ARCHIVE_FAILURES.inc()
                log.exception("cannot copy incident %s to DynamoDB", row.id)
                continue
            await store.mark_archived(row.id)
        if len(rows) < PAGE:
            break
        after = (rows[-1].created_at, rows[-1].id)
    await note_queue(store)


async def shutdown_copying(
    task: asyncio.Task[None], store: IncidentStore, archive: Archive, seconds: float = 10
) -> None:
    """Stops the periodic copy and makes one more pass, so a shutdown does not leave the last
    reports only on this server's disk. The pass gets `seconds` and no more: Kubernetes kills the
    pod when its grace period ends (deploy/helm/opspilot/templates/app.yaml), finished or not."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    try:
        await asyncio.wait_for(copy_waiting(store, archive), seconds)
    except TimeoutError:
        log.warning("the final archive copy ran out of time; the rest waits in PostgreSQL")
        await note_queue(store)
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
