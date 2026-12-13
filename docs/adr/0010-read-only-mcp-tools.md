# ADR-0010: Agents reach the cluster through a read-only MCP server

- **Status:** Accepted
- **Date:** 2026-12-11

## Context

The Diagnostics agent needs facts from Kubernetes: pod status, logs, events, memory. A model can be
tricked by text it reads (prompt injection in a log line), so whatever it can call must be unable
to do harm even when the model is fully fooled.

## Options

1. **Tools as Python functions inside the api.** Least code, but the tools share the api's process
   and permissions and can only be used by this one program.
2. **Let the agent run `kubectl`.** Most flexible and most dangerous: one bad argument deletes
   things.
3. **A separate MCP server with a small fixed set of read-only tools.** MCP (Model Context
   Protocol) is the open standard for giving tools to AI clients, so the same server also works
   with other clients.

## Decision

Option 3. [`mcp_server/`](../../mcp_server) offers three tools over Streamable HTTP. On the server
it runs as its own ServiceAccount whose Role allows reading pods, logs, events and metrics in one
namespace, and nothing else. On a laptop and in the eval gate the same tools read a made-up cluster
from `fixtures/`, so answers can be checked.

## Consequences

- Safety does not depend on the model behaving: Kubernetes itself refuses writes. A CI job on a
  throwaway cluster (kind) checks the refusals, for example that secrets cannot be read.
- The agent can only look. Fixing things stays with the engineer, which is the intent.
- One more service and one more network hop for each tool call.
- The eval gate tests the tools against the made-up cluster, not a real one. The kind job covers
  the real API separately.
