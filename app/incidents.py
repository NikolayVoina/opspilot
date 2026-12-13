"""Hot storage: finished incidents in the server's own database, newest first."""

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Index,
    MetaData,
    Table,
    Text,
    false,
    func,
    insert,
    select,
    tuple_,
    update,
)
from sqlalchemy.engine import Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.settings import get_settings

metadata = MetaData()
incidents = Table(
    "incidents",
    metadata,
    Column("id", Text, primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("description", Text, nullable=False),
    Column("report", JSON, nullable=False),
    # Whether app/archive.py has copied it to cold storage
    Column("archived", Boolean, nullable=False, server_default=false()),
    # The API-key client that asked (app/auth.py). Empty only for rows from before this column.
    Column("client", Text, nullable=False, server_default=""),
)
# The id settles the order of incidents from the same moment, so a page never repeats or skips one.
Index("incidents_newest", incidents.c.created_at.desc(), incidents.c.id.desc())
# The list a client sees. The client is the first column, so one client's page does not read another's.
Index(
    "incidents_by_client",
    incidents.c.client,
    incidents.c.created_at.desc(),
    incidents.c.id.desc(),
)
Index(
    "incidents_not_archived",
    incidents.c.created_at,
    postgresql_where=~incidents.c.archived,
    sqlite_where=~incidents.c.archived,
)


def database_url() -> str:
    """PostgreSQL on the server, a file on a laptop."""
    if url := get_settings().database_url:
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    path = Path(get_settings().incident_db)
    path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite+aiosqlite:///{path.as_posix()}"


def utc(time: datetime) -> datetime:
    return time.replace(tzinfo=UTC) if time.tzinfo is None else time.astimezone(UTC)


def to_cursor(row: Row[*tuple[Any, ...]]) -> str:
    return base64.urlsafe_b64encode(f"{utc(row.created_at).isoformat()} {row.id}".encode()).decode()


def from_cursor(cursor: str) -> tuple[datetime, str]:
    """ValueError when it is not one of ours."""
    time, incident_id = base64.urlsafe_b64decode(cursor).decode().split(" ")
    return datetime.fromisoformat(time), incident_id


class IncidentStore:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine
        self.saved = asyncio.Event()

    async def save(
        self,
        incident_id: str,
        description: str,
        report: dict[str, Any],
        at: datetime | None = None,
        client: str = "",
    ) -> None:
        row = {
            "id": incident_id,
            "created_at": at or datetime.now(UTC),
            "description": description,
            "report": report,
            "client": client,
        }
        async with self.engine.begin() as db:
            await db.execute(insert(incidents).values(row))
        self.saved.set()

    async def restore(
        self,
        incident_id: str,
        created_at: datetime,
        description: str,
        report: dict[str, Any],
        client: str = "",
    ) -> bool:
        """Puts back an incident that the archive already has. False when it was here already."""
        row = {
            "id": incident_id,
            "created_at": created_at,
            "description": description,
            "report": report,
            "archived": True,
            "client": client,
        }
        try:
            async with self.engine.begin() as db:
                await db.execute(insert(incidents).values(row))
        except IntegrityError:
            return False
        return True

    async def not_archived(
        self, limit: int = 50, after: tuple[datetime, str] | None = None
    ) -> list[Row[*tuple[Any, ...]]]:
        """Rows not yet copied, oldest first; `after` is the (created_at, id) of the last one seen."""
        query = select(incidents).where(~incidents.c.archived)
        if after is not None:
            query = query.where(tuple_(incidents.c.created_at, incidents.c.id) > tuple_(*after))
        order = (incidents.c.created_at, incidents.c.id)
        async with self.engine.connect() as db:
            return list((await db.execute(query.order_by(*order).limit(limit))).all())

    async def unarchived(self) -> tuple[int, datetime | None]:
        """How many rows wait for the archive, and when the oldest of them was saved."""
        query = select(func.count(), func.min(incidents.c.created_at)).where(~incidents.c.archived)
        async with self.engine.connect() as db:
            count, oldest = (await db.execute(query)).one()
        return int(count), oldest

    async def mark_archived(self, incident_id: str) -> None:
        change = update(incidents).where(incidents.c.id == incident_id).values(archived=True)
        async with self.engine.begin() as db:
            await db.execute(change)

    async def load(self, incident_id: str, client: str | None = None) -> dict[str, Any] | None:
        """`client` set: only that API-key client's row. None: any row, for the restore path."""
        query = select(incidents.c.report).where(incidents.c.id == incident_id)
        if client is not None:
            query = query.where(incidents.c.client == client)
        async with self.engine.connect() as db:
            return (await db.execute(query)).scalar_one_or_none()

    async def newest(
        self, limit: int, before: str | None = None, client: str | None = None
    ) -> tuple[list[Row[*tuple[Any, ...]]], str | None]:
        """One page, and the cursor of the next page if there is one.

        `client` set: only that API-key client's incidents. None: every row, for the restore path.
        """
        order = (incidents.c.created_at.desc(), incidents.c.id.desc())
        query = select(incidents.c.id, incidents.c.created_at, incidents.c.description)
        if client is not None:
            query = query.where(incidents.c.client == client)
        if before:
            place = tuple_(incidents.c.created_at, incidents.c.id)
            query = query.where(place < tuple_(*from_cursor(before)))
        async with self.engine.connect() as db:
            rows = list((await db.execute(query.order_by(*order).limit(limit + 1))).all())
        more = len(rows) > limit
        rows = rows[:limit]
        return rows, to_cursor(rows[-1]) if more else None


@asynccontextmanager
async def open_store() -> AsyncIterator[IncidentStore]:
    # Pre-ping, because the database restarts when its settings change.
    engine = create_async_engine(database_url(), pool_pre_ping=True)
    try:
        yield IncidentStore(engine)
    finally:
        await engine.dispose()
