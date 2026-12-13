import asyncio
from contextlib import asynccontextmanager

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app import graph as g
from app import jobs, main
from tests.test_incident import CHUNK, FakeModel, answers, reports, routes
from tests.test_shared import FakeStore, api


def build(model):
    @asynccontextmanager
    async def open_tools():
        yield None

    return g.build_graph(model, lambda q: [CHUNK], open_tools, InMemorySaver(), retry_delay=0)


def model():
    return FakeModel(
        router=[routes("runbook")],
        runbook=[answers("Roll back [1].")],
        reporter=[reports("Bad release [1].", next_steps=["Roll back [1]."])],
    )


def test_the_graph_waits_for_a_person_then_carries_on():
    graph = build(model())

    async def go():
        paused = await main.run_incident(graph, "payments-api is broken", needs_approval=True)
        config = {"configurable": {"thread_id": paused["incident_id"]}}
        decision = {"approve": False, "note": "freeze week", "by": "oncall"}
        return paused, await graph.ainvoke(Command(resume=decision), config)

    paused, done = asyncio.run(go())
    question = paused["__interrupt__"][0].value
    assert "Roll back" in question["report"] and question["description"] == "payments-api is broken"
    assert "report" in paused and "Rejected by oncall: freeze week" not in paused["report"]
    assert "Rejected by oncall: freeze week. Do not act on the next steps." in done["report"]
    assert [s["event"] for s in done["steps"] if s["node"] == "approval"] == ["rejected"]


def test_without_approval_the_graph_does_not_stop():
    result = asyncio.run(main.run_incident(build(model()), "payments-api is broken"))
    assert "__interrupt__" not in result and not any(
        s["node"] == "approval" for s in result["steps"]
    )


def test_the_api_asks_a_person_and_saves_only_the_decided_report():
    store = FakeStore()

    async def scenario(http):
        main.app.state.jobs = jobs.JobStore()
        main.app.state.background = background = jobs.Background()
        body = {"description": "payments-api is broken", "approval": True}
        address = (await http.post("/v1/investigations", json=body)).headers["location"]
        await asyncio.gather(*background.tasks)
        waiting = (await http.get(address)).json()
        saved_before = dict(store.saved)
        decided = await http.post(f"{address}/decision", json={"approve": True, "note": "go"})
        await asyncio.gather(*background.tasks)
        again = await http.post(f"{address}/decision", json={"approve": True})
        return (
            waiting,
            saved_before,
            decided.status_code,
            (await http.get(address)).json(),
            again.status_code,
        )

    waiting, saved_before, decided, done, again = api(build(model()), store, scenario)
    assert waiting["status"] == "waiting" and "Roll back" in waiting["question"]["report"]
    assert saved_before == {}
    assert decided == 202
    assert done["status"] == "done" and "Approved by anonymous. go" in done["report"]["report"]
    assert done["report"]["incident_id"] in store.saved
    assert again == 409
