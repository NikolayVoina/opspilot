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

import app.approvals  # noqa: F401 - adds its table to `metadata`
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
        db.execute(text("DELETE FROM approvals"))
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


def test_one_client_does_not_see_anothers_incidents(database):
    async def scenario():
        async with open_store() as store:
            await store.save("a", "alpha's", {"n": 1}, client="alpha")
            await store.save("b", "beta's", {"n": 2}, client="beta")
            await store.save("old", "from before", {"n": 0}, client="")
            listed, _ = await store.newest(20, client="alpha")
            hidden = await store.load("b", "alpha")
            own = await store.load("b", "beta")
            nobody = await store.newest(20, client="anonymous")
            return [r.id for r in listed], hidden, own, [r.id for r in nobody[0]]

    ids, hidden, own, anonymous = asyncio.run(scenario())
    assert ids == ["a"]
    assert hidden is None and own == {"n": 2}
    assert anonymous == []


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
                "INSERT INTO incidents (id, created_at, description, report, client)"
                " SELECT n::text, now() - n * interval '1 minute', 'x', '{}',"
                # 'demo' is only the oldest rows. A scan of the newest index would read the
                # whole table to find them; the client index does not.
                " CASE WHEN n > 19979 THEN 'demo' ELSE 'other' END"
                " FROM generate_series(1, 20000) n"
            )
        )
        db.execute(text("ANALYZE incidents"))

        def plan(sql: str) -> str:
            return "\n".join(r[0] for r in db.execute(text(sql)))

        every = plan(
            "EXPLAIN SELECT id FROM incidents WHERE (created_at, id) < (now(), 'x')"
            " ORDER BY created_at DESC, id DESC LIMIT 21"
        )
        one_client = plan(
            "EXPLAIN SELECT id FROM incidents WHERE client = 'demo'"
            " AND (created_at, id) < (now(), 'x')"
            " ORDER BY created_at DESC, id DESC LIMIT 21"
        )
    assert "incidents_newest" in every and "Seq Scan" not in every
    assert "incidents_by_client" in one_client and "Seq Scan" not in one_client
