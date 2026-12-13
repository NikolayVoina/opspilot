# ADR-0003: LangGraph runs the agents as an explicit graph

- **Status:** Accepted
- **Date:** 2026-12-11

## Context

An incident goes through several steps with different duties: Guard, Router, Diagnostics, Runbook,
Reporter. The order must be predictable (an on-call engineer has to trust it), each step must be
testable alone, tool loops must be bounded, and progress should survive a restart.

## Options

1. **One big prompt with tools.** Least code, but one prompt does everything, so nothing can be
   tested or fixed alone, and the path differs from run to run.
2. **Plain Python functions called in order.** Explicit and simple, but saving progress, retries
   and streaming of steps would be written by hand.
3. **LangGraph.** The path is a graph in code: nodes are agents, edges are the allowed moves, and a
   checkpointer saves the state after each node.
4. **A role-play framework** (CrewAI, AutoGen). Agents decide among themselves who speaks next;
   good for open exploration, hard to bound and to test.

## Decision

Option 3. The graph is in [`app/graph.py`](../../app/graph.py): a fixed order, at most 5 rounds of
tool calls for Diagnostics, and state saved to PostgreSQL on the server (SQLite on a laptop) through
LangGraph's checkpointer ([`app/checkpoints.py`](../../app/checkpoints.py)).

## Consequences

- The path of every incident is known in advance and visible in the trace, node by node.
- The Router has its own exam in the eval gate, because it is one node with one output.
- A simple question skips the nodes it does not need, which saves model calls.
- The project depends on LangGraph's release pace and its checkpoint table layout.
- The fixed order cannot handle a problem that needs a path nobody drew. That is on purpose.
