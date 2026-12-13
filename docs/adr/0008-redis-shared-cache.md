# ADR-0008: Redis as the cache shared by the api and LiteLLM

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

Option 3. LiteLLM caches exact replies for 15 minutes. The api shares investigations by meaning
([`app/shared.py`](../../app/shared.py), [`app/share_redis.py`](../../app/share_redis.py)), and
never merges reports that name different services. Redis holds nothing that cannot be rebuilt, so
it runs without persistence.

## Consequences

- A thousand equal reports cost one investigation.
- If Redis is down, nothing breaks: LiteLLM calls the model, and each copy of the api shares in its
  own memory.
- After a Redis restart both caches start empty.
- Sharing by meaning can be wrong in both directions. The threshold and the "different services are
  never merged" rule are covered by tests ([`tests/test_shared.py`](../../tests/test_shared.py)).
