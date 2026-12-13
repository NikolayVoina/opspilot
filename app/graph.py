"""Incident graph: Guard -> Router -> Diagnostics and/or Runbook -> Reporter."""

import asyncio
import json
import operator
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, TypedDict

import structlog
from langfuse import observe
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, ValidationError

from app import telemetry
from app.citations import format_context
from app.guardrails import (
    GuardVerdict,
    attack_mode,
    attack_score,
    attack_threshold,
    redact,
    remove_destructive,
)
from app.prompts import Prompt, load_prompt, tagged
from app.rag import Chunk
from app.resilience import CallFailed, call_with_retry
from app.tools import ALLOWED_TOOLS, Toolbox

Route = Literal["runbook", "diagnostics", "both", "out_of_scope"]
Chat = Callable[..., Awaitable[Any]]

OUT_OF_SCOPE = "No runbook covers this."
BLOCKED = "This message was blocked by a guardrail."
MAX_ROUNDS = 5
TOOL_TIMEOUT = 10
# The first search after a start also downloads the embedding model.
SEARCH_TIMEOUT = 90
log = structlog.get_logger(__name__)
# Whoever started an investigation can watch its steps as they happen (app/a2a.py streams them).
STEP_LISTENER: ContextVar[Callable[["Step"], None] | None] = ContextVar(
    "step_listener", default=None
)


class RouteDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str
    route: Route


class RunbookAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    covered: bool
    answer: str


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str
    evidence: list[str]
    next_steps: list[str]
    gaps: list[str]

    def markdown(self) -> str:
        sections = {
            "Evidence": [f"- {x}" for x in self.evidence],
            "Next steps": [f"{n}. {x}" for n, x in enumerate(self.next_steps, 1)],
            "Gaps": [f"- {x}" for x in self.gaps],
        }
        parts = [f"## Summary\n{self.summary}"]
        parts += [f"## {title}\n" + "\n".join(lines) for title, lines in sections.items() if lines]
        return "\n\n".join(parts)


class Step(TypedDict):
    time: str
    incident_id: str
    node: str
    event: str
    detail: dict[str, Any]


class State(TypedDict, total=False):
    incident_id: str
    # The trace of the investigation, where feedback and grades are attached later
    trace_id: str
    description: str
    blocked: str
    route: Route
    chunks: list[dict[str, Any]]
    runbook_answer: str
    runbook_error: str
    findings: str
    simulated: bool
    report: str
    # Set by the client: a person must approve the report before it is final.
    needs_approval: bool
    steps: Annotated[list[Step], operator.add]


class Audit:
    """Collects a node's steps and prints each one as a log line, the journal of what agents did."""

    def __init__(self, state: State, node: str):
        self.incident_id, self.node = state["incident_id"], node
        self.steps: list[Step] = []

    def add(self, event: str, **detail: Any) -> None:
        step = Step(
            time=datetime.now(UTC).isoformat(),
            incident_id=self.incident_id,
            node=self.node,
            event=event,
            detail=detail,
        )
        self.steps.append(step)
        # `step`, not `event`: structlog keeps `event` for the message itself.
        log.info(
            "agent_step", incident_id=self.incident_id, node=self.node, step=event, detail=detail
        )
        if listener := STEP_LISTENER.get():
            listener(step)


def to_messages(system: Prompt, user: str) -> list[dict[str, Any]]:
    return [{"role": "system", "content": system.text}, {"role": "user", "content": user}]


def after_guard(state: State) -> str:
    return END if state.get("blocked") else "router"


def after_router(state: State) -> str:
    """For `both`, diagnostics goes first: its facts tell the runbook search what to look for."""
    return {"both": "diagnostics", "out_of_scope": "reporter"}.get(state["route"], state["route"])


def after_reporter(state: State) -> str:
    return "approval" if state.get("needs_approval") else END


class Decision(BaseModel):
    """A person's answer to a report that waits for approval."""

    model_config = ConfigDict(extra="forbid")
    approve: bool
    note: str = ""
    by: str = "unknown"


def approved(report: str, decision: Decision) -> str:
    if decision.approve:
        return f"{report}\n\n_Approved by {decision.by}. {decision.note}_".rstrip()
    return (
        f"{report}\n\n_Rejected by {decision.by}: {decision.note or 'no reason given'}."
        " Do not act on the next steps._"
    )


def after_diagnostics(state: State) -> str:
    return "runbook" if state["route"] == "both" else "reporter"


async def structured[T: BaseModel](chat: Chat, system: Prompt, user: str, schema: type[T]) -> T:
    """Ask for JSON that fits the schema, and ask once more if the reply does not fit."""
    messages = to_messages(system, user)
    reply = await chat(messages, schema=schema, prompt=system)
    try:
        return schema.model_validate_json(reply.content or "")
    except ValidationError:
        reply = await chat(messages, schema=schema, prompt=system, fresh=True)
        return schema.model_validate_json(reply.content or "")


def counted(verdict: GuardVerdict, decided_by: str, classifier: str) -> GuardVerdict:
    telemetry.GUARD_VERDICTS.labels(
        verdict=verdict.verdict, decided_by=decided_by, classifier=classifier
    ).inc()
    return verdict


async def judge_message(chat: Chat, description: str) -> GuardVerdict:
    """Two layers. A small classifier spots plain prompt injection in milliseconds and for free;
    the LLM judge reads what it lets through, and also knows the other kinds of misuse.

    The classifier blocks only in `enforce` mode. In `shadow` mode the judge decides alone; the
    classifier's opinion is added to the reason and counted next to the judge's verdict
    (opspilot_guard_verdicts_total), so the two can be compared on live traffic before it is
    trusted to block. A judge reply that is not a verdict blocks: silence is not permission."""
    mode = attack_mode()
    score = await asyncio.to_thread(attack_score, description) if mode != "off" else 0.0
    suspicious = score >= attack_threshold()
    said = "off" if mode == "off" else "attack" if suspicious else "safe"
    if suspicious and mode == "enforce":
        block = GuardVerdict(reason=f"The attack classifier is {score:.0%} sure.", verdict="block")
        return counted(block, "classifier", said)
    system = await load_prompt("guard")
    try:
        verdict = await structured(chat, system, tagged("incident", description), GuardVerdict)
    except ValidationError:
        invalid = GuardVerdict(reason="the guard reply was not valid", verdict="block")
        return counted(invalid, "invalid_reply", said)
    if suspicious:
        verdict.reason += f" [classifier, shadow mode: {score:.0%} sure it is an attack]"
    return counted(verdict, "judge", said)


async def decide_route(chat: Chat, description: str) -> RouteDecision:
    system = await load_prompt("router")
    return await structured(chat, system, tagged("incident", description), RouteDecision)


def build_graph(
    chat: Chat,
    retrieve: Callable[[str], list[Chunk]],
    open_tools: Callable[[], AbstractAsyncContextManager[Toolbox]],
    checkpointer: Any,
    *,
    retry_delay: float = 0.5,
) -> Any:
    @observe(name="guard", as_type="guardrail")
    async def guard(state: State) -> State:
        audit = Audit(state, "guard")
        # A reply that is not a verdict comes back as a block: the investigation stops here.
        verdict = await judge_message(chat, state["description"])
        audit.add(f"{verdict.verdict}ed", reason=verdict.reason)
        if verdict.verdict == "allow":
            return {"steps": audit.steps}
        return {"blocked": verdict.reason, "report": BLOCKED, "steps": audit.steps}

    @observe(name="router", as_type="agent")
    async def router(state: State) -> State:
        audit = Audit(state, "router")
        try:
            decision = await decide_route(chat, state["description"])
        except ValidationError:
            decision = RouteDecision(reason="the router reply was not valid", route="both")
        audit.add("routed", route=decision.route, reason=decision.reason)
        return {"route": decision.route, "steps": audit.steps}

    @observe(name="runbook", as_type="agent")
    async def runbook(state: State) -> State:
        audit = Audit(state, "runbook")
        findings = state.get("findings", "")
        query = f"{state['description']}\n{findings}".strip()
        try:
            chunks = await call_with_retry(
                lambda: asyncio.to_thread(retrieve, query),
                timeout=SEARCH_TIMEOUT,
                base_delay=retry_delay,
                on_error=lambda n, e: audit.add("search_error", attempt=n, error=e),
            )
        except CallFailed as e:
            audit.add("search_failed", error=str(e))
            return {"runbook_error": str(e), "steps": audit.steps}
        audit.add("searched", found=[f"{c.source}#{c.section}" for c in chunks])
        inputs = [
            tagged("runbook_chunks", format_context(chunks)),
            tagged("incident", state["description"]),
        ]
        if findings:
            inputs.append(tagged("tool_results", findings))
        system = await load_prompt("runbook")
        try:
            reply = await structured(chat, system, "\n\n".join(inputs), RunbookAnswer)
        except ValidationError:
            audit.add("bad_reply")
            return {"runbook_error": "the runbook reply was not valid", "steps": audit.steps}
        audit.add("answered", covered=reply.covered)
        return {
            "chunks": [vars(c) for c in chunks],
            "runbook_answer": reply.answer if reply.covered else "",
            "steps": audit.steps,
        }

    @observe(name="tool", as_type="tool")
    async def call_tool(tools: Toolbox, audit: Audit, name: str, raw_args: str) -> str:
        if name not in ALLOWED_TOOLS:
            audit.add("tool_blocked", tool=name)
            return f"TOOL BLOCKED: {name} is not allowed"
        try:
            args = json.loads(raw_args or "{}")
        except json.JSONDecodeError:
            audit.add("tool_bad_arguments", tool=name)
            return "TOOL FAILED: the arguments are not valid JSON"
        try:
            output = await call_with_retry(
                lambda: tools.call(name, args),
                timeout=TOOL_TIMEOUT,
                base_delay=retry_delay,
                on_error=lambda n, e: audit.add("tool_error", tool=name, attempt=n, error=e),
            )
        except CallFailed as e:
            audit.add("tool_failed", tool=name, args=args, error=str(e))
            return f"TOOL FAILED: {name}: {e}"
        safe = redact(output)
        audit.add("tool_ok", tool=name, args=args, redacted=safe != output)
        return safe

    async def investigate(tools: Toolbox, audit: Audit, description: str) -> tuple[str, list[str]]:
        specs = [s for s in await tools.specs() if s["function"]["name"] in ALLOWED_TOOLS]
        system = await load_prompt("diagnostics")
        messages = to_messages(system, tagged("incident", description))
        outputs: list[str] = []
        for _ in range(MAX_ROUNDS):
            reply = await chat(messages, tools=specs, prompt=system)
            if not reply.tool_calls:
                return reply.content or "\n".join(outputs), outputs
            calls = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.function.name, "arguments": c.function.arguments},
                }
                for c in reply.tool_calls
            ]
            messages.append({"role": "assistant", "content": reply.content, "tool_calls": calls})
            for c in reply.tool_calls:
                output = await call_tool(tools, audit, c.function.name, c.function.arguments)
                outputs.append(output)
                messages.append({"role": "tool", "tool_call_id": c.id, "content": output})
        audit.add("round_limit", rounds=MAX_ROUNDS)
        return "\n".join(outputs), outputs

    @observe(name="diagnostics", as_type="agent")
    async def diagnostics(state: State) -> State:
        audit = Audit(state, "diagnostics")
        try:
            async with open_tools() as tools:
                findings, outputs = await investigate(tools, audit, state["description"])
        except Exception as e:  # noqa: BLE001 - any failure of a tool must not stop the incident
            while isinstance(e, ExceptionGroup):
                e = e.exceptions[0]
            error = str(e) or type(e).__name__
            audit.add("diagnostics_failed", error=error)
            return {"findings": f"TOOL FAILED: diagnostics: {error}", "steps": audit.steps}
        audit.add("diagnosed", tool_calls=len(outputs))
        simulated = any('"source": "fixtures"' in o for o in outputs)
        return {"findings": findings, "simulated": simulated, "steps": audit.steps}

    @observe(name="reporter", as_type="agent")
    async def reporter(state: State) -> State:
        audit = Audit(state, "reporter")
        runbook_answer, findings = state.get("runbook_answer"), state.get("findings")
        runbook_error = state.get("runbook_error")
        if runbook_answer or findings:
            inputs = [tagged("incident", state["description"])]
            if runbook_answer:
                inputs.append(tagged("runbook_answer", runbook_answer))
            if findings:
                inputs.append(tagged("tool_results", findings))
            if runbook_error:
                inputs.append(tagged("gaps", f"The runbook search failed: {runbook_error}"))
            elif not runbook_answer and state["route"] != "diagnostics":
                inputs.append(tagged("gaps", OUT_OF_SCOPE))
            system = await load_prompt("reporter")
            try:
                reply = await structured(chat, system, "\n\n".join(inputs), Report)
                report = reply.markdown()
            except ValidationError:
                audit.add("bad_reply")
                report = "\n\n".join(inputs)
        elif runbook_error:
            report = f"The runbook search failed, so there is no answer: {runbook_error}"
        else:
            report = OUT_OF_SCOPE
        safe = remove_destructive(redact(report))
        if safe != report:
            audit.add("report_cleaned")
        report = safe
        if state.get("simulated"):
            report += "\n\n_Cluster data is simulated (fixtures), not from a real cluster._"
        audit.add("reported", characters=len(report))
        return {"report": report, "steps": audit.steps}

    @observe(name="approval", as_type="guardrail")
    async def approval(state: State) -> State:
        """Stops the graph and waits, for minutes or days, until a person decides. The checkpointer
        keeps the state, so any copy of the api can carry on from here when the answer comes."""
        audit = Audit(state, "approval")
        answer = interrupt(
            {
                "ask": "Approve this report and its next steps?",
                "description": state["description"],
                "report": state["report"],
            }
        )
        decision = Decision.model_validate(answer)
        audit.add(
            "approved" if decision.approve else "rejected", by=decision.by, note=decision.note
        )
        return {"report": approved(state["report"], decision), "steps": audit.steps}

    graph = StateGraph(State)
    graph.add_node("guard", guard)
    graph.add_node("router", router)
    graph.add_node("runbook", runbook)
    graph.add_node("diagnostics", diagnostics)
    graph.add_node("reporter", reporter)
    graph.add_node("approval", approval)
    graph.add_edge(START, "guard")
    graph.add_conditional_edges("guard", after_guard, ["router", END])
    graph.add_conditional_edges("router", after_router, ["runbook", "diagnostics", "reporter"])
    graph.add_edge("runbook", "reporter")
    graph.add_conditional_edges("diagnostics", after_diagnostics, ["runbook", "reporter"])
    graph.add_conditional_edges("reporter", after_reporter, ["approval", END])
    graph.add_edge("approval", END)
    return graph.compile(checkpointer=checkpointer)
