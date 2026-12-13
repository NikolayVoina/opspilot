"""The restore rehearsal without AWS: moto answers boto3 the way DynamoDB would."""

import asyncio
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from moto import mock_aws

from app.archive import Archive, copy_waiting
from app.incidents import open_store
from app.restore import restore
from tests.test_incidents import database  # noqa: F401


@pytest.fixture
def archive(monkeypatch):
    """A table with the keys and the index of infra/base/main.tf."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    with mock_aws():
        table = boto3.resource("dynamodb").create_table(
            TableName="opspilot-incidents",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "incident_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": name, "AttributeType": "S"}
                for name in ("incident_id", "month", "place")
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "newest",
                    "KeySchema": [
                        {"AttributeName": "month", "KeyType": "HASH"},
                        {"AttributeName": "place", "KeyType": "RANGE"},
                    ],
                    "Projection": {
                        "ProjectionType": "INCLUDE",
                        "NonKeyAttributes": ["created_at", "description"],
                    },
                }
            ],
        )
        yield Archive(table)


def test_a_new_server_gets_its_history_back(database, archive):  # noqa: F811
    start = datetime.now(UTC) - timedelta(days=70)

    async def old_server():
        async with open_store() as store:
            for n in range(12):  # spread over three months
                at = start + timedelta(days=n * 6)
                await store.save(f"i{n:02}", f"problem {n}", {"report": f"fix {n}"}, at=at)
            await copy_waiting(store, archive)
            rows, _ = await store.newest(100)
            return [(r.id, r.description) for r in rows]

    async def new_server():
        async with open_store() as store:
            first = await restore(store, archive, limit=1000)
            second = await restore(store, archive, limit=1000)
            rows, _ = await store.newest(100)
            waiting = await store.not_archived()
            return (
                first,
                second,
                [(r.id, r.description) for r in rows],
                waiting,
                await store.load("i03"),
            )

    before = asyncio.run(old_server())
    with database.begin() as db:  # the server is gone, and its database with it
        db.exec_driver_sql("DELETE FROM incidents")
    first, second, after, waiting, report = asyncio.run(new_server())

    assert first == (12, 0)
    assert second == (0, 12)  # a second run changes nothing
    assert after == before
    assert waiting == []  # nothing is copied to the archive a second time
    assert report == {"report": "fix 3"}


def test_only_the_newest_are_restored_when_asked(database, archive):  # noqa: F811
    now = datetime.now(UTC)
    for n in range(5):
        archive.save(f"i{n}", now - timedelta(hours=n), f"problem {n}", {})

    async def scenario():
        async with open_store() as store:
            counts = await restore(store, archive, limit=2)
            rows, _ = await store.newest(100)
            return counts, [r.id for r in rows]

    assert asyncio.run(scenario()) == ((2, 0), ["i0", "i1"])
