import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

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
