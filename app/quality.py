"""How good are the answers in production? Two signals, both written to Langfuse as scores.

A person says whether a report helped (POST /v1/incident/{id}/feedback). And a stronger model grades a
sample of live reports the way the eval gate grades test cases, so a drop in quality shows up
between releases, on questions nobody wrote a test for.
"""

import asyncio
import contextvars
import re
from contextlib import AbstractContextManager
from typing import Any, NamedTuple

import structlog
from fastapi import Request
from langfuse import get_client, observe, propagate_attributes
from pydantic import BaseModel, ConfigDict

from app import telemetry
from app.citations import format_context
from app.graph import Chat, State, structured
from app.prompts import load_prompt, tagged
from app.rag import Chunk
from app.settings import get_settings

log = structlog.get_logger(__name__)
# Langfuse accepts ids of up to 200 ASCII characters.
ID = re.compile(r"[\x21-\x7e]{1,200}")
SKIPPED_ROUTES = ("blocked", "out_of_scope")
running: set[asyncio.Task[None]] = set()


class Caller(NamedTuple):
    """Who asks, and in which conversation. Langfuse groups traces, cost and scores by these."""

    user_id: str | None = None
    session_id: str | None = None


NOBODY = Caller()


def who_asks(request: Request) -> Caller:
    """The user is the client whose API key was checked (app/auth.py), so it cannot be made up.
    The session is what the client names in X-Session-Id: it only groups traces, it grants nothing."""
    session = request.headers.get("x-session-id", "")
    return Caller(
        getattr(request.state, "client", None), session if ID.fullmatch(session) else None
    )


def trace_attributes(who: Caller, kind: str) -> AbstractContextManager[Any]:
    """Put the caller on the current trace and on every model call made inside it."""
    return propagate_attributes(user_id=who.user_id, session_id=who.session_id, tags=[kind])


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str
    grounded: bool
    actionable: bool


def sample_rate() -> float:
    return get_settings().online_eval_sample_rate


def sampled(trace_id: str, rate: float) -> bool:
    """Decided by the trace id, so the same trace always gets the same answer. Ids are random."""
    return int(trace_id[-8:], 16) < rate * 2**32


@observe(name="online-eval", as_type="evaluator")
async def judge_report(judge: Chat, state: State) -> Verdict:
    chunks = [Chunk(**c) for c in state.get("chunks", [])]
    parts = [
        tagged("incident", state["description"]),
        tagged("runbook_chunks", format_context(chunks)),
        tagged("tool_results", state.get("findings", "")),
        tagged("report", state["report"]),
    ]
    with propagate_attributes(tags=["online-eval"], metadata={"incident_id": state["incident_id"]}):
        return await structured(judge, await load_prompt("judge"), "\n\n".join(parts), Verdict)


async def evaluate(judge: Chat, state: State) -> None:
    """Grade one live report and attach the grades to its trace. Never raises."""
    trace_id = state["trace_id"]
    try:
        verdict = await judge_report(judge, state)
    except Exception as e:  # noqa: BLE001 - grading is extra; its failure must not be anyone's error
        log.warning("online_eval_failed", incident_id=state["incident_id"], error=type(e).__name__)
        return
    for name in ("grounded", "actionable"):
        passed = getattr(verdict, name)
        get_client().create_score(
            trace_id=trace_id,
            name=name,
            value=float(passed),
            data_type="BOOLEAN",
            comment=verdict.reason,
            # The same id on a retry replaces the score instead of adding a second one.
            score_id=f"{trace_id}-{name}",
        )
        telemetry.ONLINE_EVALS.labels(metric=name, passed=str(passed).lower()).inc()
    log.info(
        "online_eval",
        incident_id=state["incident_id"],
        grounded=verdict.grounded,
        actionable=verdict.actionable,
    )


def evaluate_sample(judge: Chat | None, state: State) -> asyncio.Task[None] | None:
    """Start grading in the background for a share of reports; the caller does not wait for it."""
    trace_id = state.get("trace_id")
    if not (judge and trace_id and sampled(trace_id, sample_rate())):
        return None
    if state.get("route", "blocked") in SKIPPED_ROUTES:
        return None
    # An empty context: the judge's own model call becomes a trace of its own, so its cost and
    # time are not added to the incident it grades.
    task = asyncio.get_running_loop().create_task(
        evaluate(judge, state), context=contextvars.Context()
    )
    running.add(task)
    task.add_done_callback(running.discard)
    return task


def record_feedback(
    incident_id: str, trace_id: str, helpful: bool, comment: str | None, who: Caller
) -> None:
    get_client().create_score(
        trace_id=trace_id,
        name="user_feedback",
        value=float(helpful),
        data_type="BOOLEAN",
        comment=comment,
        # One opinion per person and incident: sending again changes it.
        score_id=f"{trace_id}-feedback-{who.user_id or 'anonymous'}",
        metadata={"incident_id": incident_id, "user_id": who.user_id},
    )
    telemetry.FEEDBACK.labels(helpful=str(helpful).lower()).inc()
    log.info("feedback", incident_id=incident_id, helpful=helpful, user_id=who.user_id)
