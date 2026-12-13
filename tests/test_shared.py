import asyncio
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from app import main, shared
from app.approvals import ApprovalStore
from app.incidents import from_cursor, metadata
from app.shared import SharedWork, same_names

AXES = ["payment", "login", "crash"]


def fake_embed(texts):
    """Same direction for texts that share a word of AXES, whatever else they say."""
    return [np.array([float(a in t) for a in AXES]) for t in texts]


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    monkeypatch.setattr(shared, "embed", fake_embed)


class Work:
    def __init__(self, error=None, seconds=0.02):
        self.runs, self.error, self.seconds = 0, error, seconds

    async def __call__(self):
        self.runs += 1
        await asyncio.sleep(self.seconds)
        if self.error:
            raise self.error
        return f"report {self.runs}"


def test_a_thousand_users_at_once_share_one_run():
    async def scenario():
        pool, work = SharedWork(60), Work()
        texts = [f"payment {'down' if n % 2 else 'is broken'}" for n in range(1000)]
        return await asyncio.gather(*(pool.run(t, work) for t in texts)), work.runs

    results, runs = asyncio.run(scenario())
    assert runs == 1
    assert {r for r, _ in results} == {"report 1"}
    assert results[-1][1] == 1000


def test_an_hour_of_outage_is_rechecked_every_fifteen_minutes(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(shared, "time", SimpleNamespace(monotonic=lambda: clock.now))

    async def scenario():
        pool, work = SharedWork(15 * 60), Work(seconds=0)
        for n in range(1000):
            clock.now = n * 3.6
            await pool.run("payment is down", work)
        return work.runs

    assert asyncio.run(scenario()) == 4


def test_different_problems_are_not_shared():
    async def scenario():
        pool, work = SharedWork(60), Work()
        await asyncio.gather(pool.run("payment down", work), pool.run("login down", work))
        # Alike, but about two different services.
        await asyncio.gather(
            pool.run("crash in payments-api", work), pool.run("crash in catalog-api", work)
        )
        return work.runs

    assert asyncio.run(scenario()) == 4


def test_two_clients_never_share_a_report():
    async def scenario():
        pool, a, b = SharedWork(60), Work(), Work()
        await asyncio.gather(
            pool.run("payment down", a, scope="team-a"),
            pool.run("payment down", b, scope="team-b"),
        )
        await pool.run("payment is broken", a, scope="team-a")  # team-a's own report again
        return a.runs, b.runs

    assert asyncio.run(scenario()) == (1, 1)


@pytest.mark.parametrize(
    "a, b, same",
    [
        ("node-1 is down", "node-2 is down", False),
        ("payments-api down", "catalog-api down", False),
        ("server 10 down", "server 11 down", False),
        ("оплата не работает", "Оплата НЕ работает!", True),
    ],
)
def test_names_must_match(a, b, same):
    assert same_names(a, b) is same


def test_a_failure_is_not_kept():
    async def scenario():
        pool = SharedWork(60)
        with pytest.raises(ValueError):
            await pool.run("payment", Work(error=ValueError()))
        await asyncio.sleep(0)
        return await pool.run("payment", Work())

    assert asyncio.run(scenario())[0] == "report 1"


def test_an_unwanted_result_is_not_kept():
    async def scenario():
        pool, work = SharedWork(60, keep=lambda r: False), Work()
        await pool.run("payment", work)
        await asyncio.sleep(0)
        await pool.run("payment", work)
        return work.runs

    assert asyncio.run(scenario()) == 2


def test_a_caller_who_leaves_does_not_stop_the_others():
    async def scenario():
        pool, work = SharedWork(60), Work(seconds=0.1)
        first = asyncio.ensure_future(pool.run("payment", work))
        await asyncio.sleep(0.05)
        first.cancel()
        return await pool.run("payment", work), work.runs

    (result, _), runs = asyncio.run(scenario())
    assert (result, runs) == ("report 1", 1)


def test_it_still_answers_without_the_embedding_model(monkeypatch):
    def broken(texts):
        raise OSError("no network")

    monkeypatch.setattr(shared, "embed", broken)

    async def scenario():
        pool, work = SharedWork(60), Work()
        await asyncio.gather(pool.run("payment", work), pool.run("login", work))
        await pool.run("payment", work)
        return work.runs

    assert asyncio.run(scenario()) == 2


class FakeGraph:
    def __init__(self):
        self.runs = 0

    async def ainvoke(self, start, config):
        self.runs += 1
        await asyncio.sleep(0.02)
        return {**start, "route": "both", "report": "payments-api is down", "steps": []}


class FakeStore:
    def __init__(self):
        self.saved = {}
        self.owners = {}

    async def save(self, incident_id, description, report, client=""):
        self.saved[incident_id] = report
        self.owners[incident_id] = client

    async def load(self, incident_id, client=None):
        report = self.saved.get(incident_id)
        if report is None:
            return None
        if client is not None and self.owners.get(incident_id, "") != client:
            return None
        return report

    async def newest(self, limit, before=None, client=None):
        from_cursor(before) if before else None
        return [], None


def api(graph, store, scenario, approvals=None):
    """Runs `scenario` against the app with these parts. Approvals default to a database in memory."""

    async def go():
        main.app.state.graph = graph
        main.app.state.store = store
        main.app.state.archive = None
        main.app.state.redis = None
        main.app.state.incidents = main.shared_incidents()
        engine = None
        if approvals is None:
            engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
            async with engine.begin() as db:
                await db.run_sync(metadata.create_all)
        main.app.state.approvals = approvals or ApprovalStore(engine)
        transport = httpx.ASGITransport(app=main.app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                return await scenario(http)
        finally:
            if engine is not None:
                await engine.dispose()

    return asyncio.run(go())


def test_the_api_investigates_a_flood_once_and_saves_it():
    graph, store = FakeGraph(), FakeStore()

    async def flood(http):
        body = {"description": "payment is down"}
        replies = await asyncio.gather(*(http.post("/v1/incident", json=body) for _ in range(1000)))
        found = await http.get(f"/v1/incident/{replies[0].json()['incident_id']}")
        missing = await http.get("/v1/incident/unknown")
        bad_page = await http.get("/v1/incidents", params={"before": "nonsense"})
        return [r.json() for r in replies], found.json(), missing.status_code, bad_page.status_code

    replies, found, missing, bad_page = api(graph, store, flood)
    assert graph.runs == 1
    assert len({r["incident_id"] for r in replies}) == len(store.saved) == 1
    assert max(r["reported_by"] for r in replies) == 1000
    assert found["report"] == "payments-api is down"
    assert (missing, bad_page) == (404, 422)


def test_metrics_count_requests_and_investigations():
    graph, store = FakeGraph(), FakeStore()

    async def scenario(http):
        await asyncio.gather(
            *(http.post("/v1/incident", json={"description": "login is down"}) for _ in range(5))
        )
        plain = await http.get("/metrics")
        rich = await http.get("/metrics", headers={"accept": "application/openmetrics-text"})
        return plain.text, rich.headers["content-type"]

    text, rich = api(graph, store, scenario)
    line = 'http_server_request_duration_seconds_count{method="POST",route="/v1/incident",status="200"}'
    assert any(row.startswith(line) for row in text.splitlines())
    assert 'opspilot_incidents_total{route="both",shared="true"}' in text
    assert rich.startswith("application/openmetrics-text")
