import asyncio
import os
from contextlib import asynccontextmanager

import pytest

from app.checkpoints import open_checkpointer
from app.graph import build_graph
from app.main import run_incident
from tests.test_incident import FakeModel, routes


@asynccontextmanager
async def no_tools():
    yield None


async def save_then_reopen():
    model = FakeModel(router=[routes("out_of_scope")])
    async with open_checkpointer() as saver:
        done = await run_incident(build_graph(model, lambda q: [], no_tools, saver), "pizza?")
    async with open_checkpointer() as saver:
        graph = build_graph(model, lambda q: [], no_tools, saver)
        config = {"configurable": {"thread_id": done["incident_id"]}}
        return done, (await graph.aget_state(config)).values


def check():
    done, saved = asyncio.run(save_then_reopen())
    assert saved["report"] == done["report"] == "No runbook covers this."


def test_incident_survives_in_sqlite(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("CHECKPOINT_DB", str(tmp_path / "c.db"))
    check()


@pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs PostgreSQL")
def test_incident_survives_in_postgres(tmp_path, monkeypatch):
    check()
