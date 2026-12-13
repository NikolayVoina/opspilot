# ADR-0018: A wait for a person is a database row; Redis only coordinates

- **Status:** Accepted
- **Date:** 2026-12-13

## Context

An investigation started with `"approval": true` stops before its report is final and waits for a
person (a LangGraph `interrupt`). LangGraph keeps the paused graph in PostgreSQL. The job that
tells a client "waiting, here is what to approve" lived only in Redis, for a day.

That made Redis the only record that a graph waits. A restart of Redis, a full memory under an
eviction policy, or the end of the TTL would delete it, and the paused graph would stay in the
database with nobody able to find or resume it: an orphaned checkpoint, and an approval that never
comes. Two decisions sent at the same moment (two people, or two copies of the api) could also both
resume the graph, because each read `waiting` before the other wrote `running`.

[ADR-0008](0008-redis-shared-cache.md) already moved jobs to a Redis that does not evict. That
removes eviction, not restarts, TTLs or the race.

## Options

1. **Persist Redis** (AOF on a volume) and keep the job there. Survives a restart, but not the TTL
   or the race, and adds a disk to a server that is cheap because it has none.
2. **All jobs in PostgreSQL.** Durable and transactional, but every poll of a running job (every
   few seconds, from every client) becomes a database read, for state that is worthless after a day.
3. **Only the wait in PostgreSQL**, in the same database as the checkpoint; Redis keeps the job for
   quick polling. Deciding is a conditional `UPDATE ... WHERE status = 'waiting'`.

## Decision

Option 3 ([`app/approvals.py`](../../app/approvals.py), table `approvals`, migration 0003). The row
is written before the job says `waiting`; if it cannot be written, the job fails instead of waiting
where it could be lost. A job Redis no longer has is read from the row. Of two decisions at once,
the database lets exactly one move the row from `waiting`; the other gets 409.

## Consequences

- A paused investigation outlives Redis: a restart, a flush, the TTL. Tested on SQLite and
  PostgreSQL ([`tests/test_durable_state.py`](../../tests/test_durable_state.py)).
- A decision resumes the graph once, whichever copy of the api receives it.
- Redis is back to what it is good at: short-lived coordination (jobs being polled, share claims,
  rate limits). Losing it costs speed and sharing, not decisions.
- One more table to migrate. Rows are small and few: only investigations that asked for approval.
- Not done: expiry of a wait nobody answers. A row stays `waiting` until someone decides.
