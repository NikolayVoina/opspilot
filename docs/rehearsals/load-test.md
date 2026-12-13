# Rehearsal: load

**Question:** is the API still quick when many people ask at once, and does a change make it slower?

## What runs

[k6](https://k6.io) is a load-testing tool: a script describes the traffic, k6 sends it and fails
the run when a limit is broken. The script is [`load/api.js`](../../load/api.js); the workflow
[`load.yml`](../../.github/workflows/load.yml) runs it every Monday, on every pull request that
changes the test, the API (`app/`) or its stack, and by hand.

| Traffic | Rate | What it exercises |
| --- | --- | --- |
| `POST /v1/ask` | 3 a second, 30 seconds at 5 | the API key and its limit, the Guard, embedding of the question, Weaviate, the gateway |
| `GET /livez`, `GET /v1/incidents`, `GET /v1/incident/{id}` | 20 a second each | FastAPI, the API key and its limit, the database with 200 saved incidents |

Requests arrive at a fixed rate whether or not earlier ones are finished (an "open model"). A test
that waits for each answer before sending the next would slow down together with the server and
hide the queue.

## Limits

| Limit | Why this number |
| --- | --- |
| under 1% failed requests | an error budget for the test itself |
| `/v1/ask`: 95 of 100 answers within 2 s | the model takes 1 s of it (two calls, the Guard and the answer); the rest is ours |
| lists and single reports: 95 of 100 within 300 ms | an index read, no model |
| `/livez`: 95 of 100 within 100 ms | Kubernetes asks it every few seconds |
| fewer than 10 requests not started in time | more means the test machine, not the API, was the limit. k6 keeps 2 seconds' worth of virtual users ready, so a short pause of the shared runner does not count |

## What it does not show

- **The model is not real.** LiteLLM answers `fast` by itself after half a second
  ([`load/litellm.yaml`](../../load/litellm.yaml)), always with the same text: the "allow" the Guard
  expects. The run is free and repeatable, but says nothing about Anthropic's rate limits or speed,
  and the Guard never blocks.
- **The limit per client is never reached.** The test's key may send far more than the test sends.
  Refusing a client that sends too much is covered by `tests/test_auth.py`.
- **`POST /v1/incident` is not loaded.** The agents need real, structured model answers. Their speed is
  measured by the eval gate, one incident at a time.
- **It runs on a GitHub runner with Docker Compose,** not on the AWS server with k3s. The numbers
  compare one week with the next; they are not the capacity of production.

## Run it by hand

```bash
export LITELLM_MASTER_KEY=sk-anything                # the gateway wants a password, any will do here
export OPSPILOT_AUTH=off                             # no client keys on a laptop
export COMPOSE_FILE="docker-compose.yml:load/compose.yml"   # the usual stack plus the mock model
docker compose up -d --build                         # start it
docker compose run --rm api python -m app.ingest     # load the runbooks into Weaviate
docker compose exec -T api python - < load/seed.py   # put 200 incidents into the list
k6 run load/api.js                                   # 2 minutes of traffic, then a table
```

CI does the same with a client key, as on a server (`API_KEYS`, and `API_KEY` for k6).

## Last run

See the newest run of the `load` workflow on GitHub; its page shows the table.
