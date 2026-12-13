"""A paused investigation keeps its place in the database, next to its checkpoint.

`POST /v1/investigations` with `"approval": true` stops the graph before the report is final and
waits for a person (app/graph.py). LangGraph keeps the paused graph in the database. Redis keeps
the job for a day (app/jobs.py), but Redis must not be the only record that a graph waits: a
restart of Redis, a full memory or the end of the day would leave a checkpoint that nobody can find
or resume. So the wait is a row here, in the same database as the checkpoint, written before the
job says `waiting`. Redis stays the quick place to poll; this row is the one that counts.

The row is also where decisions meet. Two people, or two copies of the api, may post a decision at
the same moment. One UPDATE moves the row from `waiting`, so only one of them resumes the graph.
"""

from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import JSON, Column, DateTime, Table, Text, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.incidents import metadata, utc
from app.jobs import Job, Status

Outcome = Literal["done", "failed"]

approvals = Table(
    "approvals",
    metadata,
    Column("job_id", Text, primary_key=True),
    # The LangGraph thread of the paused graph, which is also the incident's id.
    Column("incident_id", Text, nullable=False),
    # The API-key client that started it: only that client may see or decide it.
    Column("client", Text, nullable=False),
    # What the person is asked: the draft report and the description it was made from.
    Column("question", JSON, nullable=False),
    # waiting -> decided -> done or failed
    Column("status", Text, nullable=False),
    Column("decided_by", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

# How a row reads as a job when Redis no longer has it. `decided` means the graph is running again.
AS_JOB: dict[str, Status] = {
    "waiting": "waiting",
    "decided": "running",
    "done": "done",
    "failed": "failed",
}


class ApprovalStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def wait(self, job: Job) -> None:
        """Records that the job waits. Raises when it cannot: a wait nobody can find is worse."""
        if job.incident_id is None or job.question is None:
            raise ValueError("a waiting job needs the paused incident and its question")
        now = datetime.now(UTC)
        row: dict[str, Any] = {
            "job_id": job.id,
            "incident_id": job.incident_id,
            "client": job.client,
            "question": job.question,
            "status": "waiting",
            "created_at": now,
            "updated_at": now,
        }
        async with self.engine.begin() as db:
            await db.execute(insert(approvals).values(row))

    async def claim(self, job_id: str, by: str) -> bool:
        """True for the one decision that moves the row from `waiting`, False for every other."""
        change = (
            update(approvals)
            .where(approvals.c.job_id == job_id, approvals.c.status == "waiting")
            .values(status="decided", decided_by=by, updated_at=datetime.now(UTC))
        )
        async with self.engine.begin() as db:
            return (await db.execute(change)).rowcount == 1

    async def finish(self, job_id: str, outcome: Outcome) -> None:
        change = (
            update(approvals)
            .where(approvals.c.job_id == job_id)
            .values(status=outcome, updated_at=datetime.now(UTC))
        )
        async with self.engine.begin() as db:
            await db.execute(change)

    async def job(self, job_id: str) -> Job | None:
        """The job as its row tells it. None when it never asked for approval."""
        query = select(approvals).where(approvals.c.job_id == job_id)
        async with self.engine.connect() as db:
            row = (await db.execute(query)).one_or_none()
        if row is None:
            return None
        return Job(
            id=row.job_id,
            status=AS_JOB[row.status],
            started_at=utc(row.created_at),
            updated_at=utc(row.updated_at),
            incident_id=row.incident_id,
            question=row.question if row.status == "waiting" else None,
            client=row.client,
        )
