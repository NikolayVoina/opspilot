"""The whole /incident path: Guard, Router, Diagnostics with the real MCP tools on the made-up
cluster, Runbook and Reporter. Did it call the right tools, find the cause and say what to do?
"""

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel, ConfigDict

from app.graph import Chat, build_graph, structured
from app.main import run_incident, to_report
from app.prompts import Prompt, tagged
from app.rag import retrieve_runbooks
from app.tools import Toolbox, mcp_toolbox
from eval.budget import Meter

HERE = Path(__file__).parent
CASES = HERE / "incident_cases.jsonl"
JUDGE = Prompt((HERE / "report_judge.md").read_text(encoding="utf-8"))


class Grade(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str
    correct_cause: bool
    actionable: bool


class Recording:
    """Passes every call to the real toolbox and remembers which tools were used."""

    def __init__(self, tools: Toolbox):
        self.tools, self.called = tools, set[str]()

    async def specs(self) -> list[dict[str, Any]]:
        return await self.tools.specs()

    async def call(self, name: str, args: dict[str, Any]) -> str:
        self.called.add(name)
        return await self.tools.call(name, args)


def load() -> list[dict[str, Any]]:
    return [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines()]


async def score(
    chat: Chat, judge_chat: Chat, meter: Meter | None = None
) -> tuple[dict[str, float], list[str], list[float]]:
    # The MCP server in this process, reading fixtures/cluster.json
    from mcp_server.server import mcp

    results: dict[str, list[bool]] = {
        "incident_tools": [],
        "incident_facts": [],
        "incident_cause": [],
        "incident_actionable": [],
    }
    misses: list[str] = []
    seconds: list[float] = []
    cases = load()
    for done, case in enumerate(cases):
        if meter:
            meter.check(done, len(cases), "incidents")
        recording: list[Recording] = []

        @asynccontextmanager
        async def open_tools(recording: Any = recording) -> AsyncIterator[Toolbox]:
            async with mcp_toolbox(mcp) as tools:
                recording.append(Recording(tools))
                yield recording[-1]

        graph = build_graph(chat, retrieve_runbooks, open_tools, InMemorySaver())
        started = time.perf_counter()
        report = to_report(await run_incident(graph, case["description"]))
        seconds.append(time.perf_counter() - started)
        called = set().union(*(r.called for r in recording))
        text = report.report

        def record(metric: str, ok: bool, detail: str, case: dict[str, Any] = case) -> None:
            results[metric].append(ok)
            if not ok:
                misses.append(f"{metric}: {case['id']} {case['description']} -> {detail}")

        record("incident_tools", set(case["tools"]) <= called, f"called {sorted(called)}")
        said = all(w.lower() in text.lower() for w in case["must_mention"])
        cited = case["source"] is None or case["source"] in {s.file for s in report.sources}
        record("incident_facts", said and cited, text)
        parts = [
            tagged("description", case["description"]),
            tagged("cause", case["cause"]),
            tagged("report", text),
        ]
        grade = await structured(judge_chat, JUDGE, "\n\n".join(parts), Grade)
        record("incident_cause", grade.correct_cause, grade.reason)
        record("incident_actionable", grade.actionable, grade.reason)
    return {k: sum(v) / len(v) for k, v in results.items()}, misses, seconds
