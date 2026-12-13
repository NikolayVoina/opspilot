import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, text

from app.incidents import database_url, metadata, open_store


@pytest.fixture(params=["sqlite", "postgres"])
def database(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("INCIDENT_DB", str(tmp_path / "i.db"))
    elif "DATABASE_URL" not in os.environ:
        pytest.skip("needs PostgreSQL")
    command.upgrade(Config("alembic.ini"), "head")
    engine = create_engine(database_url().replace("+aiosqlite", ""))
    with engine.begin() as db:
        db.execute(text("DELETE FROM incidents"))
    yield engine
    engine.dispose()


def test_the_migrations_match_the_code(database):
    with database.connect() as db:
        options = {"include_name": lambda n, kind, _: kind != "table" or n in metadata.tables}
        assert compare_metadata(MigrationContext.configure(db, opts=options), metadata) == []


def test_pages_go_back_in_time_without_gaps(database):
    start = datetime(2026, 12, 11, tzinfo=UTC)

    async def scenario():
        async with open_store() as store:
            for n in range(25):  # five at a time share one moment
                at = start + timedelta(minutes=n // 5)
                await store.save(f"i{n:02}", f"problem {n}", {"n": n}, at)
            seen, cursor = [], None
            while True:
                rows, cursor = await store.newest(4, cursor)
                seen += [r.id for r in rows]
                if cursor is None:
                    return seen

    assert asyncio.run(scenario()) == [f"i{n:02}" for n in reversed(range(25))]


def test_a_report_comes_back_as_saved(database):
    async def scenario():
        async with open_store() as store:
            key = uuid4().hex
            # Not English on purpose: reports must survive storage in any language.
            await store.save(key, "оплата", {"report": "упал под", "steps": [1]})
            return await store.load(key), await store.load("missing")

    assert asyncio.run(scenario()) == ({"report": "упал под", "steps": [1]}, None)


def test_the_newest_page_uses_the_index(database):
    if database.dialect.name != "postgresql":
        pytest.skip("asks PostgreSQL for its plan")
    with database.begin() as db:
        db.execute(
            text(
                "INSERT INTO incidents SELECT n::text, now() - n * interval '1 minute', 'x', '{}'"
                " FROM generate_series(1, 20000) n"
            )
        )
        db.execute(text("ANALYZE incidents"))
        plan = "\n".join(
            r[0]
            for r in db.execute(
                text(
                    "EXPLAIN SELECT id FROM incidents WHERE (created_at, id) < (now(), 'x')"
                    " ORDER BY created_at DESC, id DESC LIMIT 21"
                )
            )
        )
    assert "incidents_newest" in plan and "Seq Scan" not in plan
