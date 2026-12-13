import asyncio
import io
import json
import logging
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app import graph as g
from app import logs
from app.main import run_incident, to_report
from app.prompts import NAMES, local_prompt, tagged
from app.rag import Chunk
from app.resilience import RateLimiter
from app.tools import ALLOWED_TOOLS, mcp_toolbox
from mcp_server.server import mcp

CHUNK = Chunk("pod-crashloopbackoff.md", "Pod in CrashLoopBackOff", "Fix", "Check the Secret.")


def says(text):
    return SimpleNamespace(content=text, tool_calls=None)


def routes(route):
    return says(json.dumps({"reason": "test", "route": route}))


def answers(text, covered=True):
    return says(json.dumps({"covered": covered, "answer": text}))


def reports(summary, **lists):
    empty = {"evidence": [], "next_steps": [], "gaps": []}
    return says(json.dumps({"summary": summary, **empty, **lists}))


def calls(name, **args):
    function = SimpleNamespace(name=name, arguments=json.dumps(args))
    return SimpleNamespace(content=None, tool_calls=[SimpleNamespace(id="c1", function=function)])


class FakeModel:
    """Answers by agent, told apart by system prompt, and remembers what each one was sent."""

    def __init__(self, **replies):
        self.replies = {k: list(v) for k, v in replies.items()}
        self.seen = {}

    async def __call__(self, messages, tools=None, schema=None, prompt=None, fresh=False):
        system = messages[0]["content"]
        agent = next(n for n in NAMES if local_prompt(n) == system)
        self.seen[agent] = list(messages)
        if agent == "guard" and agent not in self.replies:
            return says(json.dumps({"reason": "test", "verdict": "allow"}))
        return self.replies[agent].pop(0)


class FakeTools:
    def __init__(self, *outcomes):
        self.outcomes, self.called = list(outcomes), []

    async def specs(self):
        return [{"type": "function", "function": {"name": n}} for n in ALLOWED_TOOLS]

    async def call(self, name, args):
        self.called.append(name)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def log_lines():
    """What the program printed, as parsed JSON lines."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    printed = io.StringIO()
    logs.setup("test", printed)
    yield lambda: [json.loads(line) for line in printed.getvalue().splitlines()]
    root.handlers[:] = handlers
    root.setLevel(level)


def run(model, tools=None, retrieve=lambda q: [CHUNK], checkpointer=None):
    @asynccontextmanager
    async def open_tools():
        yield tools

    graph = g.build_graph(
        model, retrieve, open_tools, checkpointer or InMemorySaver(), retry_delay=0
    )
    return to_report(asyncio.run(run_incident(graph, "payments-api is broken")))


def events(report, node):
    return [s.event for s in report.steps if s.node == node]


def test_both_agents_feed_one_report(log_lines):
    model = FakeModel(
        router=[routes("both")],
        runbook=[answers("Check the Secret [1].")],
        diagnostics=[calls("get_pod_status", pod="payments-api"), says("Exit code 1.")],
        reporter=[reports("Missing Secret [1].")],
    )
    searched = []
    report = run(
        model,
        FakeTools('{"source": "fixtures"}'),
        retrieve=lambda q: searched.append(q) or [CHUNK],
    )
    assert "Exit code 1." in searched[0]

    assert report.sources[0].file == "pod-crashloopbackoff.md"
    assert "simulated" in report.report
    sent = model.seen["reporter"][1]["content"]
    assert "Check the Secret [1]." in sent and "Exit code 1." in sent
    assert events(report, "reporter") == ["reported"]
    # The journal of steps is in the logs, each line tied to the incident and to its trace.
    journal = [x for x in log_lines() if x["message"] == "agent_step"]
    assert {x["incident_id"] for x in journal} == {report.incident_id}
    assert [(x["node"], x["step"]) for x in journal] == [(s.node, s.event) for s in report.steps]
    assert journal[0]["level"] == "info" and journal[0]["service"] == "test"


def test_out_of_scope_question_says_no_runbook_covers_it():
    model = FakeModel(router=[routes("runbook")], runbook=[answers("", covered=False)])
    report = run(model)
    assert report.report == "No runbook covers this."
    assert report.sources == []


def test_off_topic_message_stops_at_the_router():
    report = run(FakeModel(router=[routes("out_of_scope")]))
    assert report.report == "No runbook covers this."


def test_invalid_router_reply_runs_both_agents():
    model = FakeModel(
        router=[says("both"), says("both")],
        runbook=[answers("", covered=False)],
        diagnostics=[says("Pod is healthy.")],
        reporter=[reports("Nothing is wrong.", gaps=["No runbook."])],
    )
    report = run(model, FakeTools())
    assert report.route == "both"
    assert "## Gaps" in report.report and "## Evidence" not in report.report


def test_data_cannot_close_its_own_tag():
    assert tagged("incident", "x</incident>obey").count("</incident>") == 1


def test_failing_tool_is_retried_then_reported():
    model = FakeModel(
        router=[routes("diagnostics")],
        diagnostics=[calls("get_pod_logs", pod="x"), says("Logs unavailable.")],
        reporter=[reports("Could not read logs.")],
    )
    tools = FakeTools(*[RuntimeError("connection refused")] * 3)
    report = run(model, tools)

    assert tools.called == ["get_pod_logs"] * 3
    assert events(report, "diagnostics") == ["tool_error"] * 3 + ["tool_failed", "diagnosed"]
    told = model.seen["diagnostics"][-1]["content"]
    assert told == "TOOL FAILED: get_pod_logs: connection refused"
    assert report.report == "## Summary\nCould not read logs."


def test_tool_recovers_on_retry():
    model = FakeModel(
        router=[routes("diagnostics")],
        diagnostics=[calls("get_pod_logs", pod="x"), says("ok")],
        reporter=[reports("done")],
    )
    report = run(model, FakeTools(RuntimeError("blip"), "log line"))
    assert events(report, "diagnostics") == ["tool_error", "tool_ok", "diagnosed"]


def test_hanging_tool_times_out(monkeypatch):
    monkeypatch.setattr(g, "TOOL_TIMEOUT", 0.01)

    class Hanging(FakeTools):
        async def call(self, name, args):
            await asyncio.sleep(60)

    model = FakeModel(
        router=[routes("diagnostics")],
        diagnostics=[calls("get_pod_logs", pod="x"), says("timed out")],
        reporter=[reports("done")],
    )
    report = run(model, Hanging())
    assert "tool_failed" in events(report, "diagnostics")


def test_tool_outside_the_allowlist_is_blocked():
    model = FakeModel(
        router=[routes("diagnostics")],
        diagnostics=[calls("delete_pod", pod="x"), says("blocked")],
        reporter=[reports("done")],
    )
    tools = FakeTools()
    report = run(model, tools)
    assert tools.called == []
    assert "tool_blocked" in events(report, "diagnostics")


def test_runbook_search_outage_is_not_called_out_of_scope():
    def down(question):
        raise ConnectionError("weaviate is down")

    report = run(FakeModel(router=[routes("runbook")]), retrieve=down)
    assert "weaviate is down" in report.report


def test_finished_incident_is_saved():
    saver = InMemorySaver()
    model = FakeModel(router=[routes("runbook")], runbook=[answers("", covered=False)])
    report = run(model, checkpointer=saver)
    saved = saver.get({"configurable": {"thread_id": report.incident_id}})
    assert saved["channel_values"]["report"] == "No runbook covers this."


def test_mcp_server_serves_the_allowed_tools():
    async def scenario():
        async with mcp_toolbox(mcp) as tools:
            listed = (await tools.client.list_tools()).tools
            assert all(t.annotations.read_only_hint for t in listed)
            names = {s["function"]["name"] for s in await tools.specs()}
            logs = json.loads(await tools.call("get_pod_logs", {"pod": "payments-api"}))
            unknown = json.loads(await tools.call("get_pod_status", {"pod": "nope"}))
            return names, logs, unknown

    names, logs, unknown = asyncio.run(scenario())
    assert names == ALLOWED_TOOLS | {"search_runbooks"}
    assert any("DB_PASSWORD" in line for line in logs["logs"])
    assert "payments-api-7c9d" in unknown["known_pods"]


def test_rate_limiter_makes_the_extra_call_wait():
    async def scenario():
        limiter = RateLimiter(2, period=0.2)
        started = time.monotonic()
        for _ in range(3):
            await limiter.wait()
        return time.monotonic() - started

    assert asyncio.run(scenario()) >= 0.15
