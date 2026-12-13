import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import archive as archive_module
from app import main, telemetry
from app.archive import Archive, copy_waiting, keep_copying, shutdown_copying
from app.incidents import open_store
from tests.test_incidents import database  # noqa: F401


class FakeTable:
    def __init__(self):
        self.items, self.broken, self.queries = {}, False, 0

    def put_item(self, Item):
        if self.broken:
            raise OSError("no AWS")
        self.items[Item["incident_id"]] = Item

    def get_item(self, Key):
        item = self.items.get(Key["incident_id"])
        return {"Item": item} if item else {}

    def query(self, IndexName, KeyConditionExpression, ScanIndexForward, Limit):
        self.queries += 1
        (month_key, month), (place_key, before) = [
            (c.get_expression()["values"][0].name, c.get_expression()["values"][1])
            for c in KeyConditionExpression.get_expression()["values"]
        ]
        found = [i for i in self.items.values() if i[month_key] == month and i[place_key] < before]
        return {"Items": sorted(found, key=lambda i: i[place_key], reverse=True)[:Limit]}


def test_pages_cross_months_without_gaps():
    archive, now = Archive(FakeTable()), datetime.now(UTC)
    for n in range(30):  # two at a time share one moment
        archive.save(f"i{n:02}", now - timedelta(days=n // 2 * 20), f"problem {n}", {})
    seen, cursor = [], None
    while True:
        items, cursor = archive.newest(4, cursor)
        seen += [i["incident_id"] for i in items]
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) == 30
    days = [int(i[1:]) // 2 for i in seen]
    assert days == sorted(days)


def test_a_bad_cursor_is_refused():
    with pytest.raises(ValueError):
        Archive(FakeTable()).newest(4, "nonsense")


def test_an_outage_of_dynamodb_loses_nothing(database):  # noqa: F811
    table = FakeTable()

    async def scenario():
        async with open_store() as store:
            table.broken = True
            # Not English on purpose: reports must survive storage in any language.
            await store.save("i1", "оплата", {"report": "упал под"})
            await copy_waiting(store, Archive(table))
            waiting = len(await store.not_archived())
            table.broken = False
            await copy_waiting(store, Archive(table))
            return waiting, await store.not_archived()

    assert asyncio.run(scenario()) == (1, [])
    assert Archive(table).load("i1") == {"report": "упал под"}


def test_a_new_incident_is_copied_at_once(database):  # noqa: F811
    table = FakeTable()

    async def scenario():
        async with open_store() as store:
            task = asyncio.create_task(keep_copying(store, Archive(table)))
            await asyncio.sleep(0.05)
            await store.save("i1", "оплата", {})
            for _ in range(100):
                await asyncio.sleep(0.02)
                if table.items:
                    break
            task.cancel()

    asyncio.run(scenario())
    assert list(table.items) == ["i1"]


def test_one_failed_row_does_not_block_the_next(database):  # noqa: F811
    class Selective(FakeTable):
        def __init__(self):
            super().__init__()
            self.refuse = {"bad"}

        def put_item(self, Item):
            if Item["incident_id"] in self.refuse:
                raise OSError("item is too large")
            super().put_item(Item)

    table = Selective()
    hour_ago = datetime.now(UTC) - timedelta(hours=1)

    async def scenario():
        async with open_store() as store:
            await store.save("bad", "old", {"report": "no"}, hour_ago, client="alpha")
            await store.save("good", "new", {"report": "yes"}, client="alpha")
            await copy_waiting(store, Archive(table))
            held = [row.id for row in await store.not_archived()]
            age = telemetry.UNARCHIVED_AGE._value.get()
            table.refuse = set()
            await copy_waiting(store, Archive(table))
            left = [row.id for row in await store.not_archived()]
            return held, age, left, telemetry.UNARCHIVED_AGE._value.get()

    held, age, left, cleared = asyncio.run(scenario())
    assert held == ["bad"]
    assert age >= 3000
    assert left == [] and cleared == 0
    assert set(table.items) == {"bad", "good"}


def test_shutdown_copies_what_is_still_waiting(database):  # noqa: F811
    table = FakeTable()

    async def scenario():
        async with open_store() as store:
            table.broken = True
            archive = Archive(table)
            task = asyncio.create_task(keep_copying(store, archive, seconds=3600))
            await store.save("i1", "оплата", {"report": "x"})
            await asyncio.sleep(0.05)
            table.broken = False
            await shutdown_copying(task, store, archive)
            return [row.id for row in await store.not_archived()]

    assert asyncio.run(scenario()) == []
    assert "i1" in table.items


def test_a_new_server_finds_an_old_incident():
    archive = Archive(FakeTable())
    report = {
        "incident_id": "i1",
        "route": "both",
        "report": "упал под",
        "sources": [],
        "steps": [],
    }
    archive.save("i1", datetime.now(UTC), "оплата", report)

    async def nothing(incident_id, client=None):
        return None

    state = SimpleNamespace(store=SimpleNamespace(load=nothing), archive=archive)
    request = SimpleNamespace(app=SimpleNamespace(state=state), state=SimpleNamespace(client=""))
    assert asyncio.run(main.saved_incident("i1", request)).report == "упал под"
    page = asyncio.run(main.archived_incidents(request, limit=20, before=None))
    assert [i.incident_id for i in page.incidents] == ["i1"]


class Refusing(FakeTable):
    """DynamoDB that refuses some items for good, such as one over its 400 KB limit."""

    def __init__(self, refuse):
        super().__init__()
        self.refuse = set(refuse)

    def put_item(self, Item):
        if Item["incident_id"] in self.refuse:
            raise OSError("item is too large")
        super().put_item(Item)


def test_a_page_full_of_bad_rows_does_not_block_the_rows_behind_it(database, monkeypatch):  # noqa: F811
    monkeypatch.setattr(archive_module, "PAGE", 4)
    bad = [f"bad{n}" for n in range(9)]  # more than two pages, all older than the good ones
    table = Refusing(bad)
    start = datetime.now(UTC) - timedelta(hours=2)

    async def scenario():
        async with open_store() as store:
            for n, name in enumerate(bad):
                await store.save(name, "old", {}, start + timedelta(seconds=n))
            await store.save("good1", "new", {})
            await store.save("good2", "new", {})
            await copy_waiting(store, Archive(table))
            return sorted(row.id for row in await store.not_archived(100))

    assert asyncio.run(scenario()) == sorted(bad)
    assert set(table.items) == {"good1", "good2"}
    assert telemetry.UNARCHIVED._value.get() == 9


def test_the_age_is_that_of_the_oldest_row_still_waiting(database):  # noqa: F811
    table = FakeTable()
    table.broken = True
    two_hours_ago = datetime.now(UTC) - timedelta(hours=2)

    async def scenario():
        async with open_store() as store:
            await store.save("old", "old", {}, two_hours_ago)
            await store.save("new", "new", {})
            failures = telemetry.ARCHIVE_FAILURES._value.get()
            await copy_waiting(store, Archive(table))
            return telemetry.ARCHIVE_FAILURES._value.get() - failures

    failed = asyncio.run(scenario())
    assert failed == 2
    assert telemetry.UNARCHIVED._value.get() == 2
    assert 2 * 3600 - 60 < telemetry.UNARCHIVED_AGE._value.get() < 2 * 3600 + 60


def test_the_last_copy_stops_when_its_time_is_up(database):  # noqa: F811
    class Slow(FakeTable):
        def put_item(self, Item):
            time.sleep(0.1)
            super().put_item(Item)

    table = Slow()

    async def scenario():
        async with open_store() as store:
            for n in range(30):
                await store.save(f"i{n:02}", "x", {})
            idle = asyncio.create_task(asyncio.sleep(3600))
            began = time.monotonic()
            await shutdown_copying(idle, store, Archive(table), seconds=0.5)
            return time.monotonic() - began, len(await store.not_archived(100))

    took, left = asyncio.run(scenario())
    assert took < 2  # well inside the pod's grace period, whatever is left
    assert 0 < left < 30  # some were copied, the rest wait in PostgreSQL for the next server
    assert telemetry.UNARCHIVED._value.get() == left


def test_the_grace_period_fits_the_shutdown():
    """Open requests, then the last archive copy, must end before Kubernetes kills the pod."""
    import re

    from app.settings import Settings

    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    requests = int(re.search(r'"--timeout-graceful-shutdown", "(\d+)"', dockerfile).group(1))
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    assert f"--timeout-graceful-shutdown {requests}" in compose
    archive = Settings.model_fields["archive_shutdown_seconds"].default
    app = Path("deploy/helm/opspilot/templates/app.yaml").read_text(encoding="utf-8")
    grace = int(re.search(r"terminationGracePeriodSeconds: (\d+)", app).group(1))
    stop = int(re.search(r"stop_grace_period: (\d+)s", compose).group(1))
    assert requests + archive + 5 <= min(grace, stop)
