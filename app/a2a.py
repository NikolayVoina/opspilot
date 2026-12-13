"""OpsPilot as an A2A agent: another team's agent hands it an incident and gets the report back.

A2A (Agent2Agent, version 1.0) is the open protocol for one agent to give work to another agent
that it did not build and cannot see inside. Three things make that possible:

- the Agent Card, a public JSON page at /.well-known/agent-card.json: what this agent can do,
  where to call it, and how to sign in;
- a Task: the work has an id and a state (submitted, working, completed, failed, rejected,
  canceled), so the caller can wait on a stream, ask again later, or cancel;
- an Artifact: the result, here the report as Markdown plus the same facts as JSON.

MCP gives a model tools; A2A gives an agent a colleague. The four agents of the graph stay plain
function calls inside one process (app/graph.py): a protocol between them would add a network
hop and a failure mode and buy nothing. A2A sits only at the edge, where the caller is another
team's program.

The caller is treated like any client: the same API keys and limits (app/auth.py), the same
redaction, and the same Guard, because a message from an agent can carry an attack as well as a
message from a person can.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from a2a.auth.user import UnauthenticatedUser, User
from a2a.helpers import new_data_part, new_task_from_user_message, new_text_part
from a2a.plugins import sequential
from a2a.plugins.otel import OpenTelemetryPlugin
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (
    DefaultServerCallContextBuilder,
    add_a2a_routes_to_fastapi,
    create_agent_card_routes,
    create_jsonrpc_routes,
)
from a2a.server.tasks import (
    DatabaseTaskStore,
    InMemoryTaskStore,
    TaskStore,
    TaskUpdater,
)
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    APIKeySecurityScheme,
    HTTPAuthSecurityScheme,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    SecurityRequirement,
    SecurityScheme,
    StringList,
    Task,
    TaskState,
)
from fastapi import FastAPI, HTTPException
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from app import telemetry
from app.auth import caller
from app.graph import BLOCKED, STEP_LISTENER, Step
from app.guardrails import redact
from app.quality import Caller
from app.settings import get_settings

log = structlog.get_logger(__name__)

RPC_PATH = "/a2a"
VERSION = "0.1.0"
MAX_CHARACTERS = 4000  # the same limit as POST /v1/incident
# The card is the same until the next deploy; a caller's copy may be this old.
CARD_CACHE = "public, max-age=300"
ARTIFACT = "incident-report"

# (app.state, description, who) -> the report, as app.main.handle does it
Investigate = Callable[[Any, str, Caller], Awaitable[Any]]


def public_url() -> str:
    """The address other agents reach this api at; the card must name it in full."""
    return get_settings().public_url.rstrip("/")


def agent_card() -> AgentCard:
    skill = AgentSkill(
        id="investigate-incident",
        name="Investigate a Kubernetes incident",
        description=(
            "Takes a description of a problem in plain words. Reads the state of the cluster "
            "(pods, logs, events, memory; read-only), finds the matching runbook, and returns a "
            "report: summary, evidence, next steps with citations, and what it could not find out. "
            "It changes nothing in the cluster."
        ),
        tags=["incident", "kubernetes", "on-call", "runbook", "diagnostics"],
        examples=[
            "payments-api is in CrashLoopBackOff since the last deploy",
            "report-worker keeps getting OOMKilled",
        ],
    )
    return AgentCard(
        name="OpsPilot",
        description="On-call assistant: investigates an incident and answers from the team's runbooks.",
        version=VERSION,
        provider=AgentProvider(
            organization="OpsPilot", url="https://github.com/NikolayVoina/opspilot"
        ),
        supported_interfaces=[
            AgentInterface(
                url=f"{public_url()}{RPC_PATH}", protocol_binding="JSONRPC", protocol_version="1.0"
            )
        ],
        # No push notifications: they make this api call an address the caller names, and the
        # network policy lets the api call only its own services.
        capabilities=AgentCapabilities(streaming=True, push_notifications=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/markdown", "application/json"],
        skills=[skill],
        # The same key as for /v1, in either header. One of the two is enough.
        security_schemes={
            "bearer": SecurityScheme(
                http_auth_security_scheme=HTTPAuthSecurityScheme(
                    scheme="Bearer", description="The client's OpsPilot API key."
                )
            ),
            "apiKey": SecurityScheme(
                api_key_security_scheme=APIKeySecurityScheme(
                    location="header",
                    name="X-API-Key",
                    description="The client's OpsPilot API key.",
                )
            ),
        },
        security_requirements=[
            SecurityRequirement(schemes={"bearer": StringList()}),
            SecurityRequirement(schemes={"apiKey": StringList()}),
        ],
    )


class Peer(User):
    """The client whose API key was checked. Tasks belong to it: nobody else can read them."""

    def __init__(self, name: str):
        self.name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self.name


class KnownCaller(DefaultServerCallContextBuilder):
    def build_user(self, request: Request) -> User:
        name = getattr(request.state, "client", None)
        return Peer(name) if name else UnauthenticatedUser()


class Tasks(TaskStore):
    """Where tasks are kept: in memory until the api has opened its database (`use`), then there,
    so that any copy of the api can answer about a task that another copy ran."""

    def __init__(self) -> None:
        self.store: TaskStore = InMemoryTaskStore()

    def use(self, engine: AsyncEngine) -> None:
        # The table (`tasks`) is the SDK's own. It is created on first use; `a2a-db` upgrades it later.
        self.store = DatabaseTaskStore(engine)

    async def save(self, task: Task, context: ServerCallContext) -> None:
        await self.store.save(task, context)

    async def get(self, task_id: str, context: ServerCallContext) -> Task | None:
        return await self.store.get(task_id, context)

    async def list(self, params: ListTasksRequest, context: ServerCallContext) -> ListTasksResponse:
        return await self.store.list(params, context)

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        await self.store.delete(task_id, context)


class IncidentExecutor(AgentExecutor):
    """Turns one A2A message into one investigation, and the investigation's steps into the
    task's status updates."""

    def __init__(self, app: FastAPI, investigate: Investigate):
        self.app, self.investigate = app, investigate

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)

        def says(text: str) -> Message:
            return updater.new_agent_message([new_text_part(text)])

        description = redact(context.get_user_input().strip())
        if not description or len(description) > MAX_CHARACTERS:
            await self.finish(
                updater.reject,
                says(f"Send the incident as text, 1 to {MAX_CHARACTERS} characters."),
            )
            return
        # The caller's context id groups its messages; in Langfuse it is the session.
        who = Caller(context.call_context.user.user_name or None, task.context_id)
        await updater.start_work(says("The investigation has started."))

        steps: asyncio.Queue[Step | None] = asyncio.Queue()

        async def forward() -> None:
            while (step := await steps.get()) is not None:
                await updater.update_status(
                    TaskState.TASK_STATE_WORKING,
                    says(f"{step['node']}: {step['event']}"),
                    metadata={"node": step["node"], "event": step["event"]},
                )

        forwarding = asyncio.create_task(forward())
        listening = STEP_LISTENER.set(steps.put_nowait)
        report, failure = None, ""
        try:
            report = await self.investigate(self.app.state, description, who)
        except Exception as e:  # noqa: BLE001 - the caller must learn that it failed, whatever the cause
            failure = type(e).__name__
            log.warning("a2a_task_failed", task_id=task.id, error=failure)
        finally:
            STEP_LISTENER.reset(listening)
            steps.put_nowait(None)
            await forwarding
        if report is None:
            await self.finish(updater.failed, says(f"The investigation failed: {failure}"))
        elif report.route == "blocked":
            # The Guard refused the message. `rejected` tells the caller not to try it again.
            await self.finish(updater.reject, says(BLOCKED))
        else:
            facts = report.model_dump(mode="json", exclude={"report", "steps"})
            await updater.add_artifact(
                [
                    new_text_part(report.report, media_type="text/markdown"),
                    new_data_part(facts, media_type="application/json"),
                ],
                name=ARTIFACT,
            )
            await self.finish(updater.complete)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """The caller stops waiting. An investigation that others share goes on for them
        (app/shared.py shields it)."""
        assert context.task_id and context.context_id
        await self.finish(TaskUpdater(event_queue, context.task_id, context.context_id).cancel)

    @staticmethod
    async def finish(end: Callable[..., Awaitable[None]], *message: Any) -> None:
        await end(*message)
        telemetry.A2A_TASKS.labels(state=end.__name__).inc()


def mount(app: FastAPI, investigate: Investigate) -> Tasks:
    """Adds the card (public, as discovery must be) and the JSON-RPC endpoint (behind the API key)."""
    card, tasks = agent_card(), Tasks()
    handler = DefaultRequestHandler(
        IncidentExecutor(app, investigate),
        tasks,
        card,
        # Spans named after the A2A method, with the task's id and state, in the caller's trace.
        plugins=sequential(OpenTelemetryPlugin()),
    )
    (rpc,) = create_jsonrpc_routes(handler, RPC_PATH, context_builder=KnownCaller())

    async def guarded(request: Request) -> Response:
        try:
            await caller(request)  # 401 without a known key, 429 past the client's limit
        except HTTPException as e:
            return JSONResponse({"detail": e.detail}, e.status_code, e.headers)
        answer: Response = await rpc.endpoint(request)
        return answer

    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card, cache_control=CARD_CACHE),
        jsonrpc_routes=[Route(RPC_PATH, guarded, methods=["POST"])],
    )
    return tasks
