# ADR-0007: PostgreSQL for recent incidents, DynamoDB as the archive

- **Status:** Accepted
- **Date:** 2026-12-11

## Context

Incident reports must be quick to list and read, and their history must survive the server, which
is destroyed after every session to save money. A managed database that runs all the time costs
more than the rest of the project together.

## Options

1. **PostgreSQL on the server only.** Quick and simple; the history dies with the server.
2. **Amazon RDS.** Managed and durable, but billed by the hour whether used or not.
3. **DynamoDB only.** Durable and nearly free when idle, but every read goes over the network, and
   LangGraph checkpoints and LiteLLM need a relational database anyway.
4. **PostgreSQL as hot storage and DynamoDB (on-demand) as cold archive.**

## Decision

Option 4. A report is saved to PostgreSQL marked as "not copied", copied to DynamoDB at once, and
retried every minute until DynamoDB confirms it (the outbox pattern,
[`app/archive.py`](../../app/archive.py)). `GET /incident/{id}` looks in hot storage first, then in
cold. The table lives in `infra/base`, which is never destroyed.

## Consequences

- If DynamoDB is down, copies are late but not lost.
- A report can still be lost if the server dies in the moment between saving and copying it.
- Two stores mean two query paths and two sets of indexes to keep in step.
- A new server starts with empty hot storage; older incidents are read from the archive.
- A restore from the archive into a new server is prepared as a rehearsal
  ([`docs/rehearsals`](../rehearsals)) and has not yet been run against real AWS.
