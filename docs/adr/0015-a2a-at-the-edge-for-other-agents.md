# ADR-0015: A2A at the edge, for other teams' agents; not between our own agents

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

Other programs that act on incidents are agents too: a ticketing agent, a ChatOps bot. They should
be able to hand an investigation to OpsPilot without knowing its REST API, wait for a result that
takes up to a minute, and see progress. A2A (Agent2Agent) 1.0 is the open standard for one agent
giving work to another: a public Agent Card for discovery, tasks with states, streaming, and
declared ways to sign in. OpsPilot already uses MCP, but MCP connects a model to tools, not an
agent to an agent.

## Options

1. **Only the REST API (`/v1/investigations`).** Already there. But every calling agent needs
   custom code for our paths, polling and report format, and nothing tells it what we can do.
2. **Rewrite the four internal agents as A2A services.** Looks "multi-agent". Adds a network hop,
   a sign-in and a failure mode between functions of one process that share state and a
   checkpointer. No team border is crossed, so the protocol solves nothing there.
3. **Expose OpsPilot as an MCP tool (`investigate_incident`).** Works for short calls. An
   investigation is long, has progress and a lifecycle, and makes its own decisions: that is a
   task for an agent, not a tool call.
4. **An A2A server at the edge, in the same api.** One skill, the same investigation as
   `/v1/incident` behind it, the official `a2a-sdk` (1.x, JSON-RPC binding).

## Decision

Option 4. [`app/a2a.py`](../../app/a2a.py) serves the Agent Card at
`/.well-known/agent-card.json` and JSON-RPC at `/a2a`. It reuses what exists: the API keys and
limits of `app/auth.py` (declared on the card as Bearer and `X-API-Key`), redaction, the Guard,
shared investigations, and the trace (the caller's `traceparent` continues in our spans). Tasks are
stored in PostgreSQL through the SDK's `DatabaseTaskStore` and belong to the client that created
them. Graph steps are streamed as `working` updates; a blocked message ends as `rejected`.

## Consequences

- Any A2A client can discover and call OpsPilot with no code written for us.
  [`eval/a2a_peer.py`](../../eval/a2a_peer.py) is such a client; the tests and the `load` workflow
  run it, so breaking the protocol breaks a build.
- One more public surface. It is kept small: the card is the only route without a key, and the
  card says nothing that the README does not.
- No push notifications: they would make the api call an address chosen by the caller (a
  server-side request forgery risk), and the network policy allows the api no such egress.
- A stream is served by the copy of the api that runs the task. Another copy can answer `GetTask`
  from the database but cannot continue the stream; a caller that loses the stream polls.
- The SDK owns the `tasks` table and creates it at start, outside our Alembic migrations.
  Old tasks are not cleaned up yet.
- The OpenTelemetry plugin of the SDK is marked experimental and may change between releases.
- We would decide again if OpsPilot had to call other agents (then it also becomes an A2A client),
  or if callers needed the approval pause (map it to `input-required`).
