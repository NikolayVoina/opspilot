# ADR-0008: Two Redis servers, one for replies and one for jobs

- **Status:** Accepted
- **Date:** 2026-12-11

## Context

In an outage many people report the same problem within minutes. Each report would start a paid
investigation of the same thing. Two savings are possible: return a saved model reply when the
request is exactly the same, and let reports with the same meaning share one investigation. Both
must work when several copies of the api run.

## Options

1. **A cache in the memory of each process.** No new service, but copies of the api do not share
   it, and it is empty after every restart.
2. **PostgreSQL tables.** Already there, but expiry and atomic "first one wins" need extra code,
   and it is slower for this job.
3. **Redis.** Built for this: keys that expire by themselves, atomic operations, and LiteLLM
   supports it as a cache out of the box.

## Decision

Option 3. LiteLLM caches exact replies for 15 minutes, on its own Redis. The api shares
investigations by meaning ([`app/shared.py`](../../app/shared.py),
[`app/share_redis.py`](../../app/share_redis.py)), and never merges reports that name different
services. Jobs, share claims and rate limits use a second Redis that does not evict a key before
its TTL. The reply cache may: it is small and uses `allkeys-lru`. Neither server writes to disk.

## Consequences

- A thousand equal reports cost one investigation.
- If Redis is down, nothing breaks: LiteLLM calls the model, and each copy of the api shares in its
  own memory.
- After a restart of the reply cache, saved model replies are gone. Jobs stay until their TTL
  unless their own Redis restarts. A job that waits for a person is also a database row
  ([ADR-0018](0018-durable-state-in-postgres-coordination-in-redis.md)), so it survives both.
- Sharing by meaning can be wrong in both directions. The threshold and the "different services are
  never merged" rule are covered by tests ([`tests/test_shared.py`](../../tests/test_shared.py)).
