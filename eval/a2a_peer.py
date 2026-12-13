"""Plays another team's agent (say, the one that opens tickets) and hands OpsPilot an incident.

It knows only the address. Everything else it learns the way any A2A client does: it reads the
Agent Card, picks the interface and the way to sign in that the card names, sends the message and
follows the task on the stream until it ends. CI runs it against the real stack, so a change that
breaks the protocol for other agents fails a build, not somebody's integration.

    API_KEY=op-... python -m eval.a2a_peer http://localhost:8000 "payments-api keeps restarting"
"""

import asyncio
import sys
from dataclasses import dataclass, field
from typing import Any

import httpx
from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.client.auth import AuthInterceptor, CredentialService
from a2a.client.client import ClientCallContext
from a2a.helpers import (
    get_data_parts,
    get_message_text,
    get_text_parts,
    new_text_message,
)
from a2a.types import AgentCard, Role, SendMessageRequest, Task, TaskState

from app.settings import get_settings

SKILL = "investigate-incident"
TERMINAL = {
    TaskState.TASK_STATE_COMPLETED,
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_REJECTED,
    TaskState.TASK_STATE_CANCELED,
}


class OneKey(CredentialService):
    """The interceptor asks for a credential by the name of a scheme on the card. We hold one
    key, and both of OpsPilot's schemes take it."""

    def __init__(self, key: str | None):
        self.key = key

    async def get_credentials(
        self, security_scheme_name: str, context: ClientCallContext | None
    ) -> str | None:
        return self.key


@dataclass
class Outcome:
    task_id: str = ""
    state: str = ""
    # What the task said while it worked, in order
    progress: list[str] = field(default_factory=list)
    report: str = ""
    facts: dict[str, Any] = field(default_factory=dict)


def state_name(state: int) -> str:
    name: str = TaskState.Name(state)
    return name.removeprefix("TASK_STATE_").lower()


def read_task(task: Task, outcome: Outcome) -> None:
    outcome.task_id, outcome.state = task.id, state_name(task.status.state)
    for artifact in task.artifacts:
        outcome.report = "\n".join(get_text_parts(artifact.parts)) or outcome.report
        for data in get_data_parts(artifact.parts):
            outcome.facts = data


async def discover(http: httpx.AsyncClient, base_url: str) -> AgentCard:
    card = await A2ACardResolver(http, base_url).get_agent_card()
    if SKILL not in [s.id for s in card.skills]:
        raise RuntimeError(f"the agent at {base_url} does not offer the skill {SKILL}")
    return card


async def delegate(
    http: httpx.AsyncClient, base_url: str, incident: str, api_key: str | None = None
) -> Outcome:
    card = await discover(http, base_url)
    client = await create_client(
        card,
        ClientConfig(httpx_client=http, streaming=True),
        interceptors=[AuthInterceptor(OneKey(api_key))],
    )
    outcome = Outcome()
    request = SendMessageRequest(message=new_text_message(incident, role=Role.ROLE_USER))
    async for event in client.send_message(request):
        if event.HasField("task"):
            read_task(event.task, outcome)
        elif event.HasField("status_update"):
            status = event.status_update.status
            outcome.state = state_name(status.state)
            if status.HasField("message"):
                outcome.progress.append(get_message_text(status.message))
        elif event.HasField("artifact_update"):
            artifact = event.artifact_update.artifact
            outcome.report = "\n".join(get_text_parts(artifact.parts))
            outcome.facts = next(iter(get_data_parts(artifact.parts)), {})
    return outcome


def problems(outcome: Outcome) -> list[str]:
    """What a caller relies on. Empty when all of it holds."""
    found = []
    if outcome.state != "completed":
        found.append(f"the task ended as {outcome.state or 'nothing'}, not completed")
    if not outcome.report.strip():
        found.append("the artifact has no report text")
    if not outcome.facts.get("incident_id"):
        found.append("the artifact's data has no incident_id")
    if not outcome.progress:
        found.append("no progress was streamed while the task ran")
    return found


async def refused_without_key(http: httpx.AsyncClient, base_url: str) -> bool:
    """The card is public; the work is not. A caller with no key must get 401, not a task."""
    card = await discover(http, base_url)
    body = {"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "none"}}
    reply = await http.post(
        card.supported_interfaces[0].url, json=body, headers={"A2A-Version": "1.0"}
    )
    return reply.status_code == 401


async def main(base_url: str, incident: str) -> int:
    secret = get_settings().api_key
    key = secret.get_secret_value() if secret else None
    async with httpx.AsyncClient(timeout=180) as http:
        failed = []
        if key and not await refused_without_key(http, base_url):
            failed.append("a call without a key was not refused with 401")
        outcome = await delegate(http, base_url, incident, key)
    failed += problems(outcome)
    print(f"task {outcome.task_id}: {outcome.state}")
    for line in outcome.progress:
        print(f"  {line}")
    print(outcome.report)
    for line in failed:
        print(f"FAILED: {line}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    address = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
    text = (
        sys.argv[2]
        if len(sys.argv) > 2
        else "payments-api is in CrashLoopBackOff since the last deploy"
    )
    sys.exit(asyncio.run(main(address, text)))
