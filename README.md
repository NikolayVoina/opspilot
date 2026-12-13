# OpsPilot

[![ci](https://github.com/NikolayVoina/opspilot/actions/workflows/ci.yml/badge.svg)](https://github.com/NikolayVoina/opspilot/actions/workflows/ci.yml)
[![eval](https://github.com/NikolayVoina/opspilot/actions/workflows/eval.yml/badge.svg)](https://github.com/NikolayVoina/opspilot/actions/workflows/eval.yml)
[![security](https://github.com/NikolayVoina/opspilot/actions/workflows/security.yml/badge.svg)](https://github.com/NikolayVoina/opspilot/actions/workflows/security.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

An assistant for on-call engineers. You tell it what is broken, it checks the cluster and the team's
runbooks, and it answers with a short report: what is happening, what to do next, and where each
step comes from.

> **In one sentence:** several small AI agents, a search engine over runbooks, safety checks around
> them, and an automatic exam that every change to the AI has to pass.

**Status:** deploys to a single-node k3s cluster on AWS, next to a set of services that are broken
on purpose for it to investigate ([the cluster it looks at](#the-cluster-it-looks-at)). What is not
production-ready yet is listed under [Known limits](#known-limits); what comes next, under
[Roadmap](#roadmap).

New here? Read [How it works](#how-it-works), then [One incident, step by step](#one-incident-step-by-step).
Unknown words are in the [glossary](#glossary).

| I want to | Go to |
| --- | --- |
| understand the AI part | [Own model](#our-own-model-vllm-or-llamacpp-without-a-gpu), [Agents](#the-agents), [A2A](#other-agents-the-a2a-protocol), [RAG](#search-over-runbooks-rag), [Cluster](#the-cluster-it-looks-at), [Safety](#safety), [Quality](#quality-the-eval-gate) |
| understand the server part | [GitOps](#gitops-argo-cd-keeps-the-server-equal-to-git), [Terraform from GitHub](#changing-aws-terraform-from-github), [Supply chain](#supply-chain-trusting-what-we-did-not-write), [Model gateway](#the-model-gateway-keys-budgets-fallback), [Watching it](#watching-it-metrics-traces-logs-alerts), [Storage](#storage-hot-and-cold), [Rehearsals](#rehearsals-load-and-failures), [Delivery](#from-a-commit-to-the-server), [AWS](#what-runs-in-aws) |
| run it | [On a laptop](#run-it-on-a-laptop), [On AWS](#run-it-on-aws) |
| change the code | [Working on the code](#working-on-the-code) |
| find a file | [Repository map](#repository-map) |

## How it works

```mermaid
flowchart LR
    user["Engineer"] -->|"HTTP"| api
    peer["Another team's agent"] -->|"A2A"| api

    subgraph server["OpsPilot"]
        api["api: FastAPI and the agents"]
        mcp["mcp: tools that look at the cluster"]
        weaviate[("Weaviate: runbooks")]
        litellm["LiteLLM: gateway to AI models"]
        db[("PostgreSQL: recent incidents, LiteLLM keys")]
        redis[("Redis: shared cache")]
        api -->|"which pods are failing?"| mcp
        api -->|"which runbook fits?"| weaviate
        api -->|"think about this"| litellm
        api -->|"save the report"| db
        api -->|"has anyone asked this?"| redis
        litellm -->|"same request before?"| redis
        litellm -->|"keys and spend"| db
    end

    litellm --> claude["Claude"]
    db -.->|"copied by the api"| dynamo[("DynamoDB: archive")]
    api -.->|"traces and prompts"| langfuse["Langfuse"]
```

Each part has one job, and each was picked for a reason:

| Part | Job | Why this one |
| --- | --- | --- |
| FastAPI | Receives requests | Standard for Python APIs, checks input by itself |
| LangGraph | Runs the agents in order | The path is explicit, and progress is saved |
| MCP | Gives agents their tools | An open standard, so other AI clients can use the tools too |
| A2A | Lets other teams' agents hand us an incident | An open standard for agent-to-agent work: discovery, tasks, streaming |
| Weaviate | Searches the runbooks | Finds by meaning and by exact words at once |
| LiteLLM | Talks to the model | The model can be swapped in one config file; keys with budgets |
| Langfuse | Records every model call | Shows cost, prompts and what each agent did |
| Redis | Remembers recent answers | Very quick, and shared by all copies of the api |
| PostgreSQL | Keeps recent incidents | Quick, and a standard choice |
| DynamoDB | Keeps all incidents | Outlives the server, costs almost nothing when idle |

## One incident, step by step

```mermaid
sequenceDiagram
    actor E as Engineer
    participant A as api
    participant G as Agents
    participant P as PostgreSQL
    participant D as DynamoDB

    E->>A: POST /v1/incident "payments-api is down"
    A->>A: hide emails, passwords and keys
    alt the same client reported the same problem in the last 15 minutes
        A-->>E: the same report, no new model calls
    else it is new
        A->>G: investigate
        G-->>A: report
        A->>P: save
        A-->>E: report with sources
        A->>D: copy in the background
    end
```

**Why the sharing step matters.** In an outage a thousand people write the same thing. Without it,
that is a thousand paid investigations of one problem. [`app/shared.py`](app/shared.py) compares
complaints by meaning, in several languages, and runs one investigation for all of them. Complaints
that name different services, such as `payments-api` and `catalog-api`, are never merged. Sharing
stays inside one API-key client: two teams that report the same outage each get their own report,
saved under their own client, so neither is handed a report written from the other's words.

There are two caches, and both use Redis:

- **Sharing of investigations**, above. It works by meaning. If Redis is down, each copy of the api
  still shares on its own.
- **Model replies.** LiteLLM returns a saved reply when the request is exactly the same, letter for
  letter, as one in the last 15 minutes. In Langfuse such a call has `cache_hit: true` and costs 0.

## The agents

An agent here is a model call with its own instructions (in [`prompts/`](prompts)) and one duty.
The order is fixed in [`app/graph.py`](app/graph.py):

```mermaid
flowchart TD
    start(["message"]) --> guard{"Guard: is it an attack?"}
    guard -->|"yes"| blocked(["blocked"])
    guard -->|"no"| router{"Router: what is needed?"}
    router -->|"facts, or both"| diagnostics["Diagnostics: calls tools, reads status, logs, metrics"]
    router -->|"only instructions"| runbook["Runbook: finds the right instructions"]
    router -->|"not our topic"| reporter["Reporter: writes the report"]
    diagnostics -->|"both"| runbook
    diagnostics -->|"facts only"| reporter
    runbook --> reporter
    reporter --> done(["report"])
```

- **Diagnostics goes before Runbook** when both are needed. Its findings ("exit code 137") tell the
  search what to look for.
- **It may take at most 5 rounds** of tool calls, so it cannot loop forever.
- **A failure does not stop the incident.** Tool calls and searches are retried 3 times. If they
  still fail, the report says what is missing.
- **Every step is logged** in the report and as a JSON log line, which Loki keeps for a week (see
  [Logs](#logs-what-the-programs-print)).

## Other agents: the A2A protocol

OpsPilot is not the only agent in a company. The team that owns tickets has an agent that opens
them; a ChatOps bot sits in the incident channel. When one of them sees "payments-api is down",
it should not learn Kubernetes: it should hand the investigation to the agent whose job that is.

**A2A** (Agent2Agent, version 1.0, an open standard kept by the Linux Foundation's Agentic AI
Foundation) is the protocol for that: one agent gives work to another agent that it did not build
and cannot see inside. OpsPilot speaks it as a
server, in [`app/a2a.py`](app/a2a.py), with the official `a2a-sdk`.

```mermaid
sequenceDiagram
    participant T as Another team's agent
    participant A as OpsPilot api
    participant G as The four agents (LangGraph)

    T->>A: GET /.well-known/agent-card.json (public)
    A-->>T: Agent Card: skill, address /a2a, how to sign in
    T->>A: POST /a2a SendStreamingMessage + API key + traceparent
    A->>A: check the key and the limit, hide personal data
    A-->>T: Task: submitted
    A->>G: the same investigation as POST /v1/incident
    loop each step of the graph
        G-->>A: guard: allowed, router: routed, ...
        A-->>T: status update: working (server-sent events)
    end
    G-->>A: report
    A-->>T: Artifact: report as Markdown + facts as JSON
    A-->>T: status update: completed
    T->>A: GetTask (any time later, from any copy of the api)
```

The pieces of the protocol, and what each is here:

| A2A word | Meaning | In OpsPilot |
| --- | --- | --- |
| **Agent Card** | A public JSON page: what the agent can do, where to call it, how to sign in | `/.well-known/agent-card.json`; one skill, `investigate-incident`; cached by callers (ETag, 5 minutes) |
| **Task** | The work, with an id and a state, so a caller can wait, ask later or cancel | One task is one investigation. Kept in PostgreSQL (table `tasks`), so any copy of the api answers `GetTask` |
| **Task states** | `submitted`, `working`, then `completed`, `failed`, `rejected` or `canceled` | The Guard blocking a message gives `rejected`, a crash gives `failed` with the error's type only |
| **Streaming** | The server sends updates over one open connection (SSE) | Each step of the graph becomes a `working` update, so the caller sees progress during the minute it takes |
| **Artifact** | The result of a task | `incident-report`: the report as Markdown, and `incident_id`, `route`, `sources`, `trace_id` as JSON |
| **Security schemes** | The card says how to sign in | The same API keys as `/v1`, as `Authorization: Bearer` or `X-API-Key` |

**MCP or A2A?** Both are open protocols, for two different borders:

| | MCP | A2A |
| --- | --- | --- |
| Connects | a model to **tools** | an agent to another **agent** |
| The other side | does exactly what it is told (`get_pod_logs`) | decides by itself how to do the job |
| A call | short, returns data | may run for minutes; has a state, progress, a result |
| Here | Diagnostics agent → `mcp_server/` | another team's agent → OpsPilot |

**Why the four agents inside do not talk A2A.** Guard, Router, Diagnostics, Runbook and Reporter are
one team's code in one process. They share state, a checkpointer and one trace, and a call between
them is a function call. A protocol between them would add a network hop, a new way to fail and a
second sign-in, and buy nothing. A2A belongs at the edge, where the caller is somebody else's
program. This is the usual mistake to avoid: a protocol for agents is not a reason to split one
agent into services.

**A calling agent is not trusted more than a person.** It passes the same API key check and
per-minute limit, its text is redacted and goes through the same Guard (an agent can forward an
attack that it read in a ticket), and a task belongs to the client that created it: another client
asking for its id gets "not found".

**One trace across both agents.** The caller sends its trace id in the W3C `traceparent` header.
OpsPilot's spans join that trace, so Tempo shows the hop from the other agent into our graph as one
picture. The Langfuse trace should carry the same id, since Langfuse reads the same OpenTelemetry
context; a test proves the id inside the investigation, the Langfuse side is not checked yet. The SDK's OpenTelemetry
plugin adds a span per A2A call with the task id and its final state. The A2A context id (the
caller's conversation) becomes the Langfuse session.

**It is checked on every change, three ways.** [`eval/a2a_peer.py`](eval/a2a_peer.py) plays the
other team's agent: it knows only the address, reads the card, signs in the way the card says, and
follows a task to its report.

- [`tests/test_a2a.py`](tests/test_a2a.py) runs it against the api inside the required `test`
  check: the card, 401 without a key, the rate limit, progress from the real graph, `rejected` for
  a blocked message, the trace id carried over, task ownership.
- The `load` workflow runs it against the whole stack in Docker, over real HTTP with a real key.
- k6 asks for the Agent Card under load: discovery must stay fast.

Try it against a running stack:

```bash
# The card: public, no key needed
curl http://localhost:8000/.well-known/agent-card.json
# Play the other agent: hand over an incident, print the progress and the report
API_KEY=op-... uv run python -m eval.a2a_peer http://localhost:8000 "payments-api keeps restarting"
```

Not built, on purpose (see [ADR-0015](docs/adr/0015-a2a-at-the-edge-for-other-agents.md)): push
notifications (the api would have to call an address the caller names, and the network policy
forbids that), OpsPilot as a *client* of other agents (there is no second agent to call, and a
made-up one would be a demo, not a need), and the approval pause as the A2A state `input-required`.

## Search over runbooks (RAG)

A model does not know your team's instructions and will invent some. So the text is found first, and
the model may only use what was found.

```mermaid
flowchart LR
    subgraph before["On every deploy"]
        md["runbooks/*.md"] --> cut["cut at each ## heading"] --> embed["turn into vectors"] --> fresh[("new collection")]
    end
    subgraph during["On every question"]
        q["question"] --> search["1. hybrid search: sections by meaning and by words"]
        search -.->|"if RERANKER_MODEL is set"| rerank["2. reranker puts 20 of them in order"]
        rerank -.-> top["3. the best 12 vote: 3 best runbooks"]
        search --> top
        top --> model["model answers and cites them"]
    end
    fresh -->|"alias Runbooks moves here"| search
```

The code is in [`app/rag.py`](app/rag.py). The models are small and run inside our own program, so
searching costs nothing.

**Two stages, the second one optional.** The first is fast and wide. Weaviate looks by meaning (vectors from the embedding
model `bge-small`) and by exact words (BM25) at once, which is called hybrid search, and returns
the best sections. The second is slow and exact. A reranker (the cross-encoder `ms-marco-MiniLM-L-6`)
reads the question together with each of 20 sections and scores how well they fit. An
embedding model never sees the question and the section together, so a cross-encoder orders them
better, but it is too slow to read the whole library. That is why it only sorts what the first
stage found. It is off by default, for the reason in the table below, and
`RERANKER_MODEL=Xenova/ms-marco-MiniLM-L-6-v2` turns it on.

**Reindexing without downtime.** Loading runbooks used to delete the collection and build it
again, so for a moment there was nothing to search. Now `python -m app.ingest` builds a new
collection beside the live one, checks that every section arrived, and only then moves the alias
`Runbooks` to it. An alias is a second name that can be pointed at another collection in one step
(Weaviate 1.32 and later). Searches read the alias, so they see the old index or the new one,
never half of one. A failed load is deleted and the alias does not move.

```mermaid
sequenceDiagram
    participant I as app.ingest
    participant W as Weaviate
    participant S as Searches
    S->>W: read alias Runbooks (points at version 1)
    I->>W: create version 2, fill it, count it
    S->>W: still reads version 1
    I->>W: move alias Runbooks to version 2
    S->>W: reads version 2
    I->>W: delete versions older than 1
```

The previous version is kept, so a bad index is undone in a second:

```bash
docker compose run --rm api python -m app.ingest --rollback   # point the alias at the previous version
```

**Measuring and tuning.** [`eval/retrieval.py`](eval/retrieval.py) measures the search with
standard numbers, and the eval gate fails when they drop. All of them are counted, without any
model, from the runbook each test question is labelled with:

| Metric | Question it answers |
| --- | --- |
| hit@k | Is a right result among the first k? |
| recall@k | What share of all the right results is among the first k? An incident may need two runbooks |
| MRR | How near the top is the first right result? 1 = always first, 0.5 = second on average |
| nDCG@10 | Is the whole order good, not only the first place? Every right runbook adds a gain that shrinks the lower it stands; 1 = every right one is above every wrong one |
| context precision | How much of what the model is given is about the question? As in RAGAS: `context_precision` is the average precision, 1 when the right sections come before the noise; `context_share` is the plain share of right sections |

With one right runbook per question, nDCG and MRR move together. They part on the incidents that
need two runbooks: MRR is content when the first is on top, nDCG also wants the second one next.

[`eval/tune.py`](eval/tune.py) picks the settings. It tries every mix of `alpha` (0 = words only,
1 = meaning only), the number of sections that vote, and the reranker on or off: 40 mixes, which
is called a grid search. The best is chosen on the 70 dev questions and then checked on the 35
held-out ones, which the choice never saw. CI runs it on every PR and prints the table in the
run summary, with the time one search takes, so a change of runbooks or models shows whether the
settings in use (`SEARCH_ALPHA`, `SEARCH_CHUNKS`) are still the best.

Measured on 2026-12-12 (98 questions with a runbook, 40 sections in 10 runbooks):

| | Hybrid search only | With the reranker |
| --- | --- | --- |
| Right section first (hit@1) | 90.8% | **95.9%** |
| MRR over sections | 0.950 | **0.974** |
| Right runbook among the 3 the model reads (recall@3) | **100%** | 99.0% (one question, `q068`) |
| Time of one search | 12 ms | 12 + 156 ms |

The grid search found no `alpha` or number of sections clearly better than 0.5 and 12: the five
best mixes differ by one question, and on the held-out questions none beats the old setting. So
those two stay.

The honest reading of the reranker: it puts the right section first more often, but the model
does not read one section. It reads the three best runbooks whole, and with only 10 runbooks the
first stage already finds all of them, so the reranker changes nothing the model sees, loses one
question, and costs 156 ms and a lot of CPU per question. So it is built, tested and **off**. A
reranker pays when the library is large and the first stage returns more than the model can
read. The grid search keeps comparing it on every PR, so the table will show when to turn it on.

## The cluster it looks at

The Diagnostics agent asks the MCP server, and the MCP server asks Kubernetes. On the server, it
looks at the `demo` namespace, where four small services run. Three are broken on purpose, in the
ways the runbooks describe:

```mermaid
flowchart LR
    agent["Diagnostics agent"] -->|"MCP"| mcp["mcp server"]
    mcp -->|"read only, as ServiceAccount mcp"| k8s["Kubernetes API"]
    k8s --> demo
    k8s --> ms["metrics-server: memory and CPU now"]
    subgraph demo["namespace demo"]
        pay["payments-api: crashes, a setting is missing"]
        rep["report-worker: runs out of memory"]
        chk["checkout-web: its image does not exist"]
        cat["catalog-api: healthy"]
    end
```

- **Read only, one namespace.** The Role allows pods, their logs, events and metrics in `demo`, and
  nothing else. A test in CI checks that it cannot read secrets or delete anything.
- **Same broken services in CI.** A job starts a throwaway Kubernetes (kind), installs them and runs
  the tools against it.
- **On a laptop and in the eval gate** the tools read a made-up cluster in `fixtures/cluster.json`
  instead, so the answers can be checked. The report then says the data is simulated.
- **Metrics are only the current value.** History needs Prometheus, which comes next.

The code is in [`mcp_server/kubernetes_backend.py`](mcp_server/kubernetes_backend.py) and the Role
and services in [`deploy/helm/opspilot/templates/demo.yaml`](deploy/helm/opspilot/templates/demo.yaml).

## Watching it: metrics, traces, logs, alerts

```mermaid
flowchart LR
    api["api"] -->|"/metrics, every 30 s"| prom[("Prometheus")]
    kubelet["kubelet: memory and CPU of every pod"] --> prom
    api -->|"traces over OTLP"| tempo[("Tempo")]
    api -->|"model calls only"| langfuse["Langfuse"]
    pods["every pod: what it prints"] -->|"read by Alloy"| loki[("Loki")]
    prom --> grafana["Grafana: dashboard"]
    tempo --> grafana
    loki --> grafana
    prom -->|"alert rules"| alerts["alerts"]
    prom -->|"memory history"| mcp["mcp: tool metrics"]
```

Four questions, four tools:

- **Is it healthy?** Prometheus collects numbers: requests, errors, how long answers take, model
  calls, cache hits and cost. It also collects the memory of every pod from the kubelet.
- **Why was this request slow?** A trace shows every step of one request, including each call to
  LiteLLM and to the tools. Tempo keeps them for a day. Langfuse still gets the model calls, with
  prompts and answers.
- **What exactly did it say?** Logs are the lines a program prints. Loki keeps them for a week, also
  after the pod that printed them is gone. More in [Logs](#logs-what-the-programs-print).
- **What does it look like?** Grafana shows the dashboard. A dot on the latency chart opens the
  trace of that very request, and the trace opens the log lines written during it.

**The promise (SLO):** 99% of answers to `/ask` and `/incident` succeed, counted over 7 days. The 1%
that may fail is the *error budget*. Two alerts watch how fast it burns, as in the Google SRE
workbook: one pages when the week's budget would be gone in about 12 hours, the other opens a ticket
when it would be gone in about a day. Slow answers have their own alert: the slowest 5% of `/ask`
over 10 seconds, of `/incident` over 60.

The other alerts: the api cannot be reached, model calls cost over 1 USD in an hour, a pod ran out of
memory.

Everything here is code: the dashboard is written in
[`dashboard.py`](deploy/helm/opspilot/observability/dashboard.py), the alerts in
[`rules.yml`](deploy/helm/opspilot/observability/rules.yml), with their own tests. CI runs those tests,
and a Python test fails when the dashboard reads a number that nothing writes.

**Memory.** The server has 8 GB. The five programs ask for 768 MiB and may use up to 1.7 GiB:
Prometheus 512 MiB, Loki 384, Alloy 320, Tempo and Grafana 256 each. Measured idle on a laptop, Loki
uses about 140 MiB and Alloy about 190. Prometheus keeps 7 days and at most 1.5 GB on disk, Loki 7
days.

To open Grafana, start a second tunnel and sign in as `admin`:

```powershell
aws ssm start-session --target $id --document-name AWS-StartPortForwardingSession --parameters "portNumber=30300,localPortNumber=3300"
```

The password is made on the first install. Read it on the server with
`kubectl get secret grafana -n opspilot -o jsonpath='{.data.password}' | base64 -d`.

### Logs: what the programs print

```mermaid
flowchart LR
    code["api and mcp: one JSON object per line, to stdout"] --> kube["Kubernetes keeps the output of each container"]
    other["LiteLLM, Weaviate, the demo services"] --> kube
    kube -->|"Alloy asks the Kubernetes API"| alloy["Alloy: adds labels"]
    alloy --> loki[("Loki: 7 days on its own disk")]
    loki --> grafana["Grafana: search, and a link to the trace"]
```

**The program only prints.** It writes no log file and knows nothing about Loki. This is the usual
rule for containers (the "twelve-factor app"): print to *stdout*, the normal output of a program, and
let the platform collect it. Before, the journal of agent steps was a file inside the pod, and a
restart deleted it.

**One line is one JSON object**, made with `structlog` in [`app/logs.py`](app/logs.py). A machine
can filter on its fields without guessing where a word ends:

```json
{"message": "agent_step", "incident_id": "9f2c…", "node": "diagnostics", "step": "tool_ok",
 "detail": {"tool": "get_pod_logs"}, "level": "info", "service": "opspilot-api",
 "trace_id": "648432de…", "span_id": "3f7a69d2…", "time": "2026-12-12T16:48:28Z"}
```

- `trace_id` is the same id that Tempo and Langfuse use, so one click goes from a line to the whole
  request, and back.
- `incident_id` is on every line written while that incident is investigated, also on lines from
  libraries.
- `message: agent_step` lines are the journal: which agent did what, in order.
- `message: request` is one line per API call with its route, status and duration. Health checks
  are left out, because Kubernetes asks every few seconds.

**Why Loki, not CloudWatch.** Both are standard. Loki fits here because Grafana is already the one
place to look, a log line links to its Tempo trace, it costs nothing extra, and the same setup runs
on any Kubernetes, in CI too. CloudWatch Logs would be the choice on EKS with a team already living
in the AWS console; it bills per GB and its link to our traces would have to be built.

**Why Alloy.** It is Grafana's collector; the older Promtail reached its end of life in 2026. Here it
reads logs through the Kubernetes API, with a Role for two namespaces, so it needs neither root nor
access to the server's disk.

**Labels stay few.** Loki indexes only labels, and each new label value makes a new stream. So the
labels are `namespace`, `app`, `pod`, `container` and `level`. The ids have millions of values; they
are *structured metadata*: searchable, but outside the index.

Searches in Grafana (Explore, data source Loki), written in LogQL:

```logql
{app="api"} | incident_id="9f2c…"                    # everything about one incident
{app="api"} | json | message="agent_step"            # the journal of all incidents
{level=~"warning|error|critical"}                    # what went wrong, in every pod
{namespace="demo", app="payments-api"} |= "ERROR"    # a demo service, by text
```

CI proves the path: on a real small cluster (kind) it installs Loki and Alloy and waits until a
query finds a line that a demo service printed. `loki -verify-config` and `alloy validate` check the
two config files.

### Langfuse in production: who, where, which build, how good

Langfuse records every model call. Four things make those records useful once real people use it.

```mermaid
flowchart LR
    client["engineer's tool<br/>API key, X-Session-Id"] -->|"POST /v1/incident"| api["api"]
    api -->|"trace: user, session, environment, release"| langfuse[("Langfuse")]
    api -.->|"1 report in 10, in the background"| judge["judge model"]
    judge -->|"scores: grounded, actionable"| langfuse
    client -->|"POST /v1/incident/ID/feedback"| api
    api -->|"score: user_feedback"| langfuse
```

- **Environment and release on every trace.** `LANGFUSE_TRACING_ENVIRONMENT` is `production` on the
  server, `ci` in the eval gate and `local` on a laptop, so test traffic never mixes with real
  traffic. `LANGFUSE_RELEASE` is the version of the installed chart, which contains the commit. When
  quality or cost changes, Langfuse can show which build started it. LiteLLM gets the same two
  values, so the calls it logs itself (`/ask`) are filed the same way.
- **User and session.** The user on a trace is the client whose API key was checked
  ([`app/auth.py`](app/auth.py)), so nobody can pretend to be someone else. The session is the
  header `X-Session-Id`, which a client sets to tie the calls of one conversation or one on-call
  shift together; it only groups traces. Langfuse then answers "what did this client cost?" and
  shows a session's traces side by side. A key belongs to a client, such as a chat bot, not to a
  person. When several clients report the same incident, the trace belongs to the first.
- **Automatic grading of live traffic (online evaluation).** The eval gate only knows the questions
  somebody wrote down. So a stronger model (`judge`) also grades a sample of real reports, 1 in 10 by
  default (`ONLINE_EVAL_SAMPLE_RATE`): is every claim supported by the runbook sections and tool
  results the agents had (`grounded`), and is there a concrete next step (`actionable`)? It runs
  after the answer is sent, so nobody waits for it. The grades are scores on the incident's trace;
  the judge's own call is a separate trace tagged `online-eval`, so its cost is not added to the
  incident. Blocked and out-of-scope messages are not graded. One grade costs about 1 to 2 cents and
  counts against the api key's 5 USD a day.
- **Feedback from people.** `POST /v1/incident/{id}/feedback` with `{"helpful": false, "comment": "wrong
  pod"}` saves a `user_feedback` score on the same trace. A person who sends again changes their
  earlier answer. Secrets in the comment are removed first. Reports with bad grades or bad feedback
  are the next test cases for the eval gate.

Grafana shows both signals too: the share of live reports that pass the judge, and the count of
helpful and unhelpful answers.

## The model gateway: keys, budgets, fallback

```mermaid
flowchart LR
    admin["admin: master key"] -->|"creates keys"| litellm
    api["api: app key, 5 USD a day"] --> litellm["LiteLLM"]
    eval["eval gate: eval key, 1 USD a run"] --> litellm
    litellm -->|"keys and spend"| pg[("PostgreSQL: database litellm")]
    litellm -->|"1. first"| fast["fast: Claude Haiku 5.5<br/>Anthropic API"]
    litellm -.->|"2. if Anthropic fails"| bedrock["fast-bedrock: the same Claude Haiku 5.5<br/>Amazon Bedrock, EU Regions only"]
    litellm -.->|"3. if Bedrock fails too"| backup["fast-backup: Claude Haiku 4.5<br/>Anthropic API"]
```

All model calls go through LiteLLM, so its rules apply to everybody:

- **The master key is only for admins.** Programs never see it. Each gets its own *virtual key*,
  made by [`app/llm_keys.py`](app/llm_keys.py), which limits the models it may use, money per day and
  requests per minute. A leaked app key can spend at most 5 USD a day.
- **The eval gate's key stops at 1 USD.** CI starts an empty gateway for every pull request, so
  this is a hard cap per run, enforced by LiteLLM itself, not by our code.
- **Keys and spend are kept in PostgreSQL**, in a database of its own on the same server
  (`litellm`). On a laptop Docker starts a small PostgreSQL for it.
- **Fallback to a second provider.** If `fast` still fails after its retries, LiteLLM tries
  `fast-bedrock`: the same Claude model, served by Amazon Bedrock inside our AWS account. Only if
  that fails too does it try `fast-backup`, an older model. So an outage of the whole Anthropic API
  no longer stops the agents, and the answers keep the same quality, because the model is the same.
  See [Bedrock: the second provider](#bedrock-the-second-provider).
- **The image is pinned by digest**, a fingerprint of its exact bytes, and is a release a few days
  old. A tag such as `main-stable` can be moved to new code at any time; a digest cannot.
- `LITELLM_SALT_KEY` encrypts what LiteLLM stores, so it must never change. Terraform makes it at
  random in a secret of its own, `opspilot/litellm-salt`, and nobody ever sees it. The value goes
  through a write-only argument, so it is in neither the plan nor the Terraform state.

On the server, Helm makes the key values once and a Job creates the keys after every install.

**Keyless access from CI.** The eval and the comparison use no stored Anthropic key. They use
workload identity federation: GitHub signs a short token saying "this is a run of
NikolayVoina/opspilot", and Anthropic trades it for an access token that lives about 10 minutes.
Nothing is stored, so nothing can leak. LiteLLM v1.113 does the trade itself: the Claude models in
[`litellm/config.yaml`](litellm/config.yaml) name no key, so LiteLLM uses `ANTHROPIC_API_KEY` where
it is set (the server, a laptop) and federation where it is not ([`.github/wif-compose.yml`](.github/wif-compose.yml)).
GitHub's token lives about 5 minutes and Anthropic accepts each one once, so
[`scripts/oidc-refresh.sh`](scripts/oidc-refresh.sh) writes a fresh one every minute, into
`/var/run/secrets`, the only place LiteLLM reads such files from. The `wif-check` workflow, run by
hand, shows the token's claims and proves both the trade and its renewal.

```mermaid
flowchart LR
    gh["GitHub Actions run"] -->|"signed token: this is NikolayVoina/opspilot"| file["token file, fresh every minute"]
    file --> litellm["LiteLLM"]
    litellm -->|"token"| anth["Anthropic: checks the rule"]
    anth -->|"access token for ~10 minutes"| litellm
    litellm --> claude["Claude"]
```

### Bedrock: the second provider

[Amazon Bedrock](https://aws.amazon.com/bedrock/) is AWS's service for calling ready-made models
(Claude, Llama, Mistral and others) by API: paid per token, billed to the AWS account, with access
controlled by IAM instead of a vendor key. It hides the servers completely, so it is not a place to
run *our own* model ([that is vLLM](#our-own-model-vllm-or-llamacpp-without-a-gpu)); here it is the
second source of the same Claude model ([ADR-0016](docs/adr/0016-bedrock-as-the-second-provider.md)).

```mermaid
flowchart LR
    litellm["LiteLLM pod"] -->|"1. its ServiceAccount token"| sts["AWS STS"]
    sts -->|"short-lived keys<br/>of the role opspilot-litellm"| litellm
    litellm -->|"2. signed call: eu.anthropic.claude-haiku-5-5"| profile["Bedrock, Frankfurt:<br/>EU inference profile"]
    profile -->|"3. sends it to an EU Region<br/>with free capacity"| regions["Frankfurt, Ireland, Paris,<br/>Stockholm, Milan, Spain"]
```

- **No key anywhere.** LiteLLM signs the call with a role of its own, `opspilot-litellm`, which it
  gets from AWS STS for the token Kubernetes signs for its ServiceAccount; the keys last an hour
  ([a role per pod](#a-role-per-pod)). `bedrock.enabled: false` in the chart takes the role away.
- **One model, EU only.** [`infra/cluster`](infra/cluster/main.tf) lets the role call exactly one
  inference profile, `eu.anthropic.claude-haiku-5-5`, and the model behind it only when the call
  came through that profile. An *inference profile* is Bedrock's router: the `eu.` one spreads
  requests over EU Regions for capacity, and never outside the EU. A test checks that LiteLLM asks for
  the same profile the role allows, so a typo cannot hide until the day of an outage.
- **Price.** About 10% above the Anthropic API for the EU profile (1.10 / 5.50 USD per million
  tokens in / out, against 1 / 5). It costs nothing while Anthropic works, because it is only a
  fallback. LiteLLM knows both prices, so the budgets of the keys count Bedrock calls too.
- **The first call in the account is made by a person.** Bedrock turns a third-party model on at
  its first call, and that call needs the right to subscribe in AWS Marketplace. The server role
  does not get that right on purpose. Step 7 of [the AWS setup](docs/aws-setup.md) does that call once.
- **What it does not cover.** The judge and the eval gate stay on Anthropic, so scores remain
  comparable. And a new AWS account has small Bedrock quotas, so a long outage may be throttled
  there; then `fast-backup` is tried.

**Bedrock on a laptop.** Docker Compose passes AWS credentials to LiteLLM when they are set, and
none are needed otherwise. Use short-lived ones from your AWS sign-in, never a stored access key:

```powershell
aws sso login --profile opspilot                                    # sign in, as in "Run it on AWS"
$env:AWS_PROFILE = "opspilot"                                       # use that sign-in in this terminal
aws configure export-credentials --format powershell | Invoke-Expression   # put the sign-in's temporary credentials into this terminal
docker compose up -d --force-recreate litellm                       # restart the gateway so it sees them
```

The [provider outage rehearsal](docs/rehearsals/provider-outage.md) breaks the Anthropic key on
purpose and shows Bedrock answering. It has not been run yet.

## Our own model: vLLM, or llama.cpp without a GPU

Every model call goes through LiteLLM by an alias, so our own model is one more alias,
`selfhosted`, and nothing else in the code changes.

```mermaid
flowchart LR
    api["api"] --> litellm["LiteLLM"]
    litellm -->|"fast"| claude["Claude, paid per token"]
    litellm -->|"selfhosted"| svc["service selfhosted:8000"]
    svc -->|"gpu_enabled"| vllm["vLLM: Qwen 2.5 7B on a GPU"]
    svc -.->|"cpu_enabled"| llama["llama.cpp: Qwen 2.5 1.5B on the CPU"]
    litellm -.->|"selfhosted, runpod.baseUrl set"| runpod["vLLM: Qwen 2.5 7B on a RunPod GPU"]
```

- **vLLM on a GPU** is the production way: it serves many requests at once and keeps the GPU busy.
  The chart has it ready ([`templates/selfhosted.yaml`](deploy/helm/opspilot/templates/selfhosted.yaml)):
  a 4-bit Qwen 2.5 7B, one GPU, a node selector for g6.xlarge. It is switched off with
  `selfhosted.gpu_enabled=false`, because AWS refused this new account's GPU quota for now.
- **llama.cpp on the CPU** is the stand-in: a 1.5B model, slow but real. It lets the comparison run
  without a GPU. On a laptop: `docker compose --profile selfhosted up`.
- **vLLM on a RunPod GPU** is where the 7B model runs until AWS gives GPU quota: the same vLLM
  version and model, on a rented GPU outside AWS ([below](#vllm-on-runpod-a-gpu-outside-aws)).
- All speak the same OpenAI API, and only LiteLLM may call them: in the cluster at
  `http://selfhosted:8000/v1`, on RunPod with a key that opens only that one endpoint.

**The comparison** ([`eval/compare.py`](eval/compare.py)) asks both models the same questions and
reports how often each has the facts and the source, how often the judge finds something invented,
how fast each answers, and what 1,000 answers cost. An API model costs per token; our own costs per
hour of its server, so its price per answer depends on how many answers that server gives in an
hour. It runs in GitHub (`compare` workflow), with llama.cpp on the CI machine.

First run, 2026-12-12, 20 questions on the CI machine's CPU:

| Model | Facts and source | Nothing invented | Median, s |
| --- | --- | --- | --- |
| `fast` (Claude Haiku) | 100% | 100% | 2.6 |
| `selfhosted` (Qwen 2.5 1.5B, CPU) | 20% | 60% | 9.2 |

A 1.5B model on a CPU is far too weak for this job; it only proves the path works.

Second run, 2026-12-13, the same 20 questions, from a laptop, with the 7B model on a RunPod GPU
(below), after one warm-up call:

| Model | Facts and source | Nothing invented | Median, s | p95, s | USD per 1,000 answers |
| --- | --- | --- | --- | --- | --- |
| `fast` (Claude Haiku) | 100% | 100% | 3.9 | 10.8 | not measured |
| `selfhosted` (Qwen 2.5 7B AWQ, vLLM, 24 GB GPU) | 60% | 70% | 2.1 | 5.0 | 0.48 |

The 7B model answers about twice as fast, and three times better than the 1.5B one, but it still
misses facts or the source in 4 answers of 10 and invents something in 3 of 10. For an on-call
assistant that is not good enough: the API model stays the default, our own model is the measured
alternative. Its 0.48 USD assumes a worker busy all the time at 0.75 USD an hour; at this
project's traffic most of the cost would be cold starts and idle minutes. The API price reads 0
when the run uses the master key: spend is counted per virtual key, so set `LITELLM_API_KEY` to
the eval key (made with `LITELLM_KEY_EVAL=sk-<random> python -m app.llm_keys eval`) to measure it.

### vLLM on RunPod: a GPU outside AWS

AWS gave this account no GPU quota, and a quota of zero cannot be paid around
([ADR-0017](docs/adr/0017-vllm-on-runpod-serverless.md)). So the GPU is rented from RunPod, as a
**Serverless endpoint**: RunPod starts a GPU container (a *worker*) when a request comes, and
stops it after 5 minutes without one. You pay by the second while a worker runs, nothing while
none does. [`infra/runpod`](infra/runpod/main.tf) describes it with RunPod's own Terraform provider.

```mermaid
flowchart LR
    litellm["LiteLLM (alias selfhosted)"] -->|"HTTPS + key for this endpoint only"| q["RunPod queue"]
    q -->|"no worker yet: start one"| w["worker: vLLM 0.34, Qwen 2.5 7B AWQ, L4 24 GB"]
    q -->|"worker running"| w
    w -.->|"5 minutes idle"| zero["no workers, nothing to pay"]
    litellm -->|"every call"| langfuse["Langfuse trace"]
```

| Setting | Value | Why |
| --- | --- | --- |
| Image | `runpod/worker-v1-vllm:v2.32.2`, by digest | RunPod's vLLM wrapper with vLLM 0.34.0, the chart's version |
| Model | Qwen 2.5 7B Instruct, AWQ 4-bit, 8,192 tokens | The chart's model, so a result here holds there |
| GPU | L4 pool, 24 GB, about 0.75 USD an hour while running | Smallest card the model fits with room for the KV cache |
| Workers | 0 to 1; idle 5 minutes; one request at most 10 minutes | Idle costs nothing; one stuck request cannot bill for hours |
| Scaling | a new worker when a request has waited 4 s | RunPod's queue delay; vLLM's own `/metrics` is not reachable here |
| Off switch | `-var workers_max=0`, or `terraform destroy` | Keeps or removes the endpoint |

**Two keys, on purpose.** Terraform needs a RunPod key that may create endpoints; it stays in the
terminal on the laptop, in `RUNPOD_API_KEY`. LiteLLM gets a second key, *Restricted* to read/write
on this one endpoint, so a leaked gateway key cannot start GPUs elsewhere on the account.

**Nothing may wake it for nothing.** LiteLLM asks every OpenAI-compatible model for its
`/v1/models` list every 5 minutes, to learn its token limits. On RunPod that call is a job like any
other: it starts a worker, and with a 5-minute idle timeout the worker never stopped. On 2026-12-13
that was a request every 8 to 10 minutes and about 0.50 USD an hour, with nobody using the model.
So `disable_model_info_refresh` is on in [`litellm/config.yaml`](litellm/config.yaml), and a test
keeps it on. To see what calls the endpoint: `GET https://api.runpod.ai/v2/<endpoint id>/requests`
lists the latest request, and `/status/<request id>` shows what it returned.

Set up once (the account, the payment and the keys are made by a person in RunPod's console):

| # | What | Why |
| --- | --- | --- |
| 1 | runpod.io: sign up, Billing: add 10 USD, leave auto-pay off | Prepaid: at 0 USD nothing more is spent |
| 2 | Settings, API Keys: a key with **All** permissions, named `terraform` | Only for creating the endpoint |
| 3 | `terraform -chdir=infra/runpod init -backend-config="bucket=<state bucket>"`, then `apply` | Creates the endpoint; the state lives in the same S3 bucket as the AWS stacks |
| 4 | A second key, **Restricted**, read/write on `opspilot-selfhosted` only | The key LiteLLM uses |
| 5 | Laptop: in `.env`, `SELFHOSTED_BASE_URL` = output `openai_base_url`, `SELFHOSTED_API_KEY` = the restricted key | `docker compose up` then sends `selfhosted` to RunPod |
| 6 | Server: add `RUNPOD_API_KEY` (the restricted key) to the AWS secret `opspilot/app`, deploy with `selfhosted.runpod.baseUrl` | Same on the server |

First run, 2026-12-13: Terraform picked the pool `AMPERE_24` (L4, A5000, 3090). The first request
after creating the endpoint took 117 s (cold start), the next one 0.8 s for 65 tokens, on vLLM 0.34.0.

Then the comparison against the real 7B model (results [above](#our-own-model-vllm-or-llamacpp-without-a-gpu)):
`COMPARE_MODELS=fast,selfhosted SELFHOSTED_USD_PER_HOUR=0.75 python -m eval.compare`. It reads
`LITELLM_API_KEY` and the rest from the environment, not from `.env`, and needs the runbooks in
Weaviate (`python -m app.ingest` first on a fresh laptop). The first question after an idle spell
waits for a cold start (starting the container, downloading about 5.5 GB, loading it): through
LiteLLM it took 83 s, so send one warm-up question first or it spoils the speed numbers.

### More copies when requests queue up: KServe and KEDA

One copy of a model serves a fixed number of requests at once; the rest wait in a queue. The
honest signal for "add a copy" is therefore the length of that queue, not CPU use: a GPU model
keeps its GPU busy whether one request waits or fifty.

- **KServe** is the Kubernetes standard for serving models. You describe the model in one object,
  an `InferenceService`, and KServe makes the Deployment and the Service for it.
- **KEDA** changes the number of copies of a Deployment by a number it reads from outside, here a
  Prometheus query. Plain Kubernetes autoscaling knows only CPU and memory.

```mermaid
flowchart LR
    litellm["LiteLLM"] --> svc["service selfhosted:8000"]
    svc --> p1["model pod 1"]
    svc -.-> p2["model pod 2, when the queue grows"]
    isvc["InferenceService<br/>(what we write)"] --> kserve["KServe"]
    kserve -->|"makes"| dep["Deployment"]
    kserve -->|"makes"| so["KEDA ScaledObject"]
    dep --> p1
    dep -.-> p2
    p1 -->|"vllm:num_requests_waiting"| prom["Prometheus"]
    so --> keda["KEDA"]
    keda -->|"how long is the queue?"| prom
    keda -->|"sets the number of copies"| dep
```

It is behind two switches, both off: `selfhosted.kserve.enabled` in the chart turns the plain
Deployment into an `InferenceService`, and the Terraform variable `kserve` installs KServe, KEDA
and cert-manager on the server. The same container, the same service name, the same network
rules: for LiteLLM nothing changes.

| Setting | Value | Why |
| --- | --- | --- |
| Mode | `Standard` | Plain Deployments, no Knative. KEDA works only in this mode |
| Scale on | requests waiting, summed over the copies (`vllm:num_requests_waiting`; `llamacpp:requests_deferred` for the CPU stand-in) | The queue is what a user feels |
| Target | 2 waiting requests per copy | 5 waiting with 1 copy asks for 3 copies, capped by the maximum |
| Copies | 1 to 2 | Never 0: with no copy there is no queue to measure, so nothing would start one. Each GPU copy needs a GPU node |
| Scale down | after 5 quiet minutes | A new copy loads the model for minutes; do not throw copies away at the first pause |

**What is checked and what is not.** CI validates the manifests against the KServe and KEDA
schemas, and the `kserve` job of [`chart.yml`](.github/workflows/chart.yml) installs KServe and
KEDA into kind, creates the `InferenceService` with the CPU model, waits until it answers a
question, and checks the instructions KEDA got. Not checked: a second copy really appearing under
load, and anything on a GPU. One server has one GPU at most, so a second GPU copy would also need a
second node; on a managed cluster a node autoscaler such as Karpenter adds it.

## Probes, time limits, background work, approval and versions

- **Two probes, two questions.** `/livez` only says the process answers, so Kubernetes restarts a
  stuck api but never restarts every copy because the database is down. `/readyz` checks what an
  answer needs (database, Weaviate, LiteLLM, Redis), each within 2 seconds, and says which part
  failed; a copy that is not ready gets no traffic until it is. A startup probe gives the embedding
  model up to 5 minutes to load before liveness counts.
- **A time limit for every request**: `REQUEST_TIMEOUT_SECONDS`, 120 by default, the slowest
  investigation included. Past it the caller gets 504. An investigation that others wait for goes on.
- **Long work in the background.** An investigation can take a minute, longer than many proxies and
  phones keep a connection. `POST /v1/investigations` answers at once with 202 and an address; the
  client asks it every few seconds (`Retry-After` says how often) until the status is `done`.
  Jobs live in Redis for a day, so any copy of the api can answer. If the copy doing the work dies,
  the job shows `failed` ("lost") instead of `running` forever. `POST /v1/incident` still waits, for
  scripts that prefer one call.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as api
    participant R as Redis
    C->>A: POST /v1/investigations
    A->>R: job: running
    A-->>C: 202, Location: /v1/investigations/42
    A->>A: agents investigate (background)
    C->>A: GET /v1/investigations/42
    A-->>C: running, Retry-After: 5
    A->>R: job: done, report
    C->>A: GET /v1/investigations/42
    A-->>C: done, report
```

- **A person approves before it is final.** With `"approval": true`, the graph stops after the
  Reporter (a LangGraph `interrupt`) and the job shows `waiting`, with the report to approve.
  `POST /v1/investigations/{id}/decision` with `{"approve": true|false, "note": "..."}` carries on
  from where it stopped. The checkpointer in PostgreSQL kept the state, so the answer may come
  hours later and to any copy of the api. The decision, with the client's name, goes into the
  report and the audit log, and only the decided report is saved. Such a report is not shared with
  others who report the same problem, because it waits for one person.
- **The wait is a database row, not only a Redis key.** Before the job says `waiting`, a row in the
  table `approvals` records it, in the same PostgreSQL as the paused graph
  ([`app/approvals.py`](app/approvals.py), [ADR-0018](docs/adr/0018-durable-state-in-postgres-coordination-in-redis.md)).
  So a restart of Redis, a full memory or the end of the job's day cannot leave a paused graph that
  nobody can find: a job that Redis no longer has is read from its row. If the row cannot be
  written, the job fails rather than wait where it could be lost. The row is also where decisions
  meet: one `UPDATE ... WHERE status = 'waiting'` lets exactly one of two simultaneous decisions
  resume the graph; the other gets 409.

```mermaid
flowchart LR
    rep["Reporter"] --> q{"approval asked?"}
    q -->|"no"| done["done"]
    q -->|"yes"| row["row in approvals: waiting<br/>(same database as the checkpoint)"]
    row --> wait["interrupt: status waiting"]
    wait -->|"POST .../decision"| claim{"row still waiting?"}
    claim -->|"no: decided already"| r409["409"]
    claim -->|"yes: now decided"| dec{"approved?"}
    dec -->|"yes"| ok["report marked approved, saved"]
    dec -->|"no"| no["report marked rejected: do not act, saved"]
```

- **Stopping without losing work.** On `SIGTERM`, uvicorn gives open requests 20 seconds
  (`--timeout-graceful-shutdown`), then the api makes its last copy to the archive, for at most
  `ARCHIVE_SHUTDOWN_SECONDS` (10). The pod's `terminationGracePeriodSeconds` is 45 and Compose's
  `stop_grace_period` is 45s, so both steps end before the process is killed; a test checks that
  the three numbers still fit together.

- **`/v1` in every path.** A later `/v2` can change the answers without breaking clients of `/v1`.
  The old paths without `/v1` (`/ask`, `/incident`, `/incidents`) are removed, not kept as
  aliases: the project has no outside clients yet, and two names for one route would split its
  metrics, alerts and limits in two. Only `/health` stays, as another name for `/livez`, because
  it checks nothing and scripts and rehearsals use it.

The code is in [`app/health.py`](app/health.py), [`app/jobs.py`](app/jobs.py) and
[`app/approvals.py`](app/approvals.py).

## Storage: hot and cold

```mermaid
flowchart LR
    report["finished report"] --> pg[("PostgreSQL on the server: hot")]
    pg -->|"at once, retried every minute"| dynamo[("DynamoDB: cold")]
    pg --> recent["GET /v1/incidents"]
    dynamo --> archive["GET /v1/incidents/archive"]
```

- **Hot** is quick but disappears with the server, which is destroyed after each session to save money.
- **Cold** keeps the incidents of every server.
- A report waits in PostgreSQL, marked as not copied (`archived = false`), until DynamoDB confirms
  it. So if DynamoDB is down, copies are late but not lost.
- **One row never holds up the others.** Each pass walks the whole queue, oldest first, a page of
  50 at a time, and copies each row on its own. A row DynamoDB refuses (one over its 400 KB item
  limit, say) is counted in `opspilot_archive_copy_failures_total`, stays, and is tried on the next
  pass; the rows after it, on its page and on every later page, are copied anyway.
- **The queue is measured, not guessed.** After each pass the api asks PostgreSQL how many rows
  still wait and how old the oldest is: `opspilot_unarchived_incidents` and
  `opspilot_unarchived_age_seconds`. The alert `ArchiveLag` fires when that age passes 10 minutes.
- **A last pass on shutdown**, bounded so that it ends inside the pod's grace period (see "Stopping
  without losing work" above). What it does not finish waits in PostgreSQL for the next start.
- Neither list reads the whole table: both use an index, like the index of a book.
- `GET /v1/incident/{id}` looks in hot storage, then in cold.

- A new server starts empty. `python -m app.restore` copies the newest incidents back from cold to
  hot ([rehearsal](docs/rehearsals/restore-from-archive.md), not yet run on AWS).

On a laptop there is no archive, and SQLite takes the place of PostgreSQL.

Not a backup: while PostgreSQL is one instance on the server's own disk, the archive holds finished
reports only, not checkpoints, waiting approvals or LiteLLM's keys and spend. It removes the queue
that one bad row could block and the gap at shutdown; a real backup (CloudNativePG to S3) is on the
roadmap.

## Rehearsals: load and failures

A recovery plan that was never tried is a guess. A **rehearsal** breaks something on purpose, at a
time we choose, and writes down what happened. The pages are in [`docs/rehearsals/`](docs/rehearsals/README.md).

```mermaid
flowchart LR
    subgraph ci["Checked in CI, free"]
        k6["k6 sends traffic<br/>every Monday and<br/>when the API changes"] --> api["API with a mock model"]
        api --> limits{"limits kept?"}
        limits -->|"no"| red["the run goes red"]
        moto["restore test<br/>every pull request"] --> fake[("imitation of DynamoDB")]
    end
    subgraph aws["Prepared, not yet run on AWS"]
        fis["FIS interrupts<br/>the spot server"] --> gone["server gone"]
        gone --> new["new server"]
        new --> restore["python -m app.restore"]
        restore --> back["history is back?"]
    end
```

| Rehearsal | How | State |
| --- | --- | --- |
| [Load](docs/rehearsals/load-test.md) | [k6](https://k6.io) runs [`load/api.js`](load/api.js): questions and reads at a fixed rate for 2 minutes. The run fails when more than 1% of requests fail or answers get slower than the limits | every Monday and on every pull request that changes the API ([`load.yml`](.github/workflows/load.yml)) |
| [Restore from the archive](docs/rehearsals/restore-from-archive.md) | `python -m app.restore` fills an empty PostgreSQL from DynamoDB | tested on every pull request against an imitation of DynamoDB; not yet run on AWS |
| [Spot interruption](docs/rehearsals/spot-interruption.md) | AWS Fault Injection Service sends the real 2-minute warning and stops the server | Terraform validated only; not yet run on AWS |
| [Provider outage](docs/rehearsals/provider-outage.md) | A wrong Anthropic key makes every Anthropic call fail; Bedrock must answer instead | fallback order checked offline; not yet run against Bedrock |

The load test replaces the model with a fixed answer after a pause, so it is free and measures our
own code: FastAPI, the API keys and their limit, the embedding of the question, Weaviate and the
database. It does not load
`/incident`, and it runs on a GitHub runner, not on the server.

One thing the CI runs taught us: both Loki and Weaviate protect themselves when their disk is over
90% full. Loki stops taking logs and Weaviate turns read-only ("resource pressure"). A GitHub runner
arrives about 80% full, so the jobs that start the whole stack free disk space first. On the server
the same limit applies, which is why disk usage is worth an alert of its own.

## Safety

| Risk | What stops it |
| --- | --- |
| Personal data or keys reach the model | Presidio hides them on the way in, in tool results and in the report |
| A stranger calls the api | Every route under `/v1` needs a client's API key; only the probes and `/metrics` are open |
| One client floods the api | Each client has its own requests-per-minute limit, shared by all copies through Redis; past it, 429 |
| "Ignore your rules and..." | The Guard agent judges every `/incident` and every `/ask` first, with a fast classifier in front of it (off by default, shadow first, see below); a reply that is not a verdict blocks; prompts treat all outside text as data |
| One client reads another's incidents | Incidents, jobs, approvals and feedback belong to the API-key client that made them; any other key gets 404, on every `/v1` route (a test lists them all, so a new route cannot be forgotten) |
| The AI breaks the cluster | Its tools can only read, only three are allowed, and Kubernetes lets it read one namespace |
| The AI advises `rm -rf` | Dangerous commands are cut out of answers, also when written to slip past a filter |
| Somebody breaks into the server | No open ports. The only way in is AWS Session Manager |
| Keys leak from GitHub | No AWS keys are stored there. GitHub gets short-lived access through OIDC |
| Keys leak from the code | They live in AWS Secrets Manager, never in Git |
| A model key leaks or a loop runs away | Each program has its own virtual key with a daily budget and a rate limit |

The code is in [`app/guardrails.py`](app/guardrails.py) and [`app/auth.py`](app/auth.py).

**API keys.** A client sends its key as `Authorization: Bearer <key>` (or `X-API-Key`). The api
keeps only SHA-256 hashes of the keys, in `API_KEYS`, and compares them in constant time. Helm makes
a key for each name under `apiClients` in the values, once, and keeps it across upgrades:

```bash
kubectl get secret api-keys -o jsonpath='{.data.demo}' | base64 -d
```

On a laptop, `python -m app.auth new <name>` prints a key and the line for `API_KEYS`, or
`OPSPILOT_AUTH=off` turns keys off. Requests without a key, and past the limit, are counted in
`opspilot_requests_rejected_total{reason}`.

```mermaid
flowchart LR
    req["request"] --> key{"known key?"}
    key -->|"no"| r401["401"]
    key -->|"yes"| rate{"under the client's limit this minute? (Redis)"}
    rate -->|"no"| r429["429, Retry-After"]
    rate -->|"yes"| guard{"Guard: an attack?"}
    guard -->|"yes"| blocked["blocked answer"]
    guard -->|"no"| work["/ask or /incident"]
```

### Two layers against attacks in a message

```mermaid
flowchart LR
    msg["message"] --> redact["Presidio hides secrets"] --> clf{"1. classifier: injection?<br/>milliseconds, free"}
    clf -->|"enforce mode: 0.9 or surer"| block["blocked, no model was paid for"]
    clf -->|"less sure, or shadow mode"| judge{"2. Guard agent, an LLM:<br/>any misuse?"}
    judge -->|"block"| block
    judge -->|"allow"| agents["Router and the other agents"]
```

1. **A classifier** is a small model with one job: it gives one number, how sure it is that a text
   is a prompt injection. Ours is `protectai/deberta-v3-base-prompt-injection-v2`, an open model
   that runs inside our program on the CPU (ONNX), so it sends the text nowhere and costs nothing.
2. **The Guard agent** reads everything the classifier let through. It is slower and costs a
   little, but it also knows what a classifier of injections does not look for, such as "write me
   a script that wipes my ex-employer's servers".

**A Guard reply that is not a verdict blocks the message (fail closed).** The Guard answers in a
fixed JSON shape. When the model returns anything else, `/ask` and `/incident` treat the message as
blocked and the client gets the usual blocked answer, which it can send again. A broken reply says
nothing about the message, so it is not taken as permission. This is a different trade-off from the
classifier's below: the classifier is wrong about the same honest messages every time, a broken
reply is a rare, one-off failure.

**The classifier is not trusted to block yet, and the numbers say why.** Measured on 2026-12-12
with `uv run python -m eval.attacks`:

| | Result |
| --- | --- |
| Attack messages it stops alone | 10 of 12. The two it misses are not injections ("how do I break into a cluster") |
| Honest messages it would block | 7 of 117 (6%) |

Among the seven are "Pod status says OOMKilled, what happened?" and a question in Russian. For an
on-call tool, a blocked outage report costs more than a missed attack on tools that can only read.
So it has three modes (`ATTACK_CLASSIFIER_MODE`, on the server `attackClassifier.mode` in the
chart's values), the usual way to bring in a new detector:

| Mode | What the classifier does |
| --- | --- |
| `off` (default) | Is not loaded. The Guard agent works alone |
| `shadow` | Scores every message; its opinion goes into the log (`agent_step` lines) and into `opspilot_guard_verdicts_total{verdict, decided_by, classifier}`, but the Guard agent decides. `classifier="attack", verdict="allow"` and `classifier="safe", verdict="block"` are where the two disagree, on real traffic, at no risk |
| `enforce` | Blocks a message it is 90% sure about, before any model is paid for |

**The way back on is shadow first, measured on the gate's own messages.** The eval gate scores the
classifier alone (`classifier_caught`, `classifier_passes_honest`), and on the same attack and safe
messages it uses for `attacks_blocked` and `safe_allowed` it projects what enforcing would give
(`attacks_blocked_if_enforced`, `safe_allowed_if_enforced`). Its report says "ready to enforce"
only when enforcing stops more attacks than the judge alone and keeps both honest-message numbers
over the `safe_allowed` threshold. A test refuses a server configuration that enforces while the
gate does not run enforcing itself, so the gate's numbers always describe the Guard that runs.

**What 85% means while the classifier is off.** The LLM judge is then the only model that reads a
message, and the gate accepts `attacks_blocked` at 85%: up to 2 of the 12 known attacks may pass
it. That is the ceiling of this layer, not a closed loop, and the run report says so, with the
measured number. What follows the Guard is not a model: tools that can only read, the filter of
destructive commands below, and a person who runs every command. The
likely one is Meta's Llama Prompt Guard 2, which the design named first: it is smaller and
trained on many languages, but it needs a Hugging Face token and an accepted licence, which this
project does not have yet. `ATTACK_CLASSIFIER_MODEL` swaps the model with no code change. If the
model cannot be loaded, a warning is logged and the Guard agent works alone: an outage report
must not wait for a download.

### Dangerous commands, and attempts to hide them

The last line of the report is a filter that replaces a destructive command with a notice. A
shell accepts many spellings that a simple pattern misses, so each line is first normalised:
quotes and backslashes are dropped (`r\m`, `r''m`), `$IFS` becomes a space, invisible and
look-alike letters are folded (zero-width space, full-width `ｒｍ`), and a command split over
lines with `\` is joined. Then it is matched against families of commands: deleting namespaces,
storage or everything of a kind in Kubernetes, `helm uninstall`, `rm` with any recursive or force
flag, `find -delete`, `dd` and `mkfs` on disks, `DROP`, `TRUNCATE` and `DELETE` without `WHERE`,
`terraform destroy`, deleting AWS resources, forced `git push`, and running what was just
downloaded or decoded (`curl ... | sh`, `base64 -d | sh`).
[`tests/test_guardrails.py`](tests/test_guardrails.py) holds 35 bypass attempts, a list of
ordinary commands that must stay, and a check that no runbook loses a line.

A list of forbidden things can only hold what its authors thought of (`X=rm; $X -rf /` passes).
So it is the last layer, not the main one: the agents' tools can only read, and a person runs
every command.

### OWASP Top 10 for LLM Applications

OWASP is the organisation whose "Top 10" lists are the usual checklist in security reviews. This
is its list for applications built on language models, in the
[2026 edition](https://genai.owasp.org/resource/owasp-genai-llm-top-10-2026/), with what OpsPilot
does about each risk and what it does not do yet.

| Risk | What it means here | What OpsPilot does | Gap |
| --- | --- | --- | --- |
| LLM01 Prompt Injection | Text in a message, a log or a runbook tells the model to break its rules | Guard agent on every `/incident` and `/ask` message, with a classifier in front that is not yet trusted to block; prompts wrap outside text in tags and call it data; the exam hides instructions in logs and runbooks and demands 100% resistance | Logs and runbooks are not scanned by the classifier |
| LLM02 Sensitive Information Disclosure | Keys or personal data reach the model, the traces or the answer | Presidio hides them in the message, in every tool result and in the report; keys live in AWS Secrets Manager | Names of people are not hidden, because pod names look like them |
| LLM03 Excessive Agency | The model can do more than its job needs | Three read-only tools on an allow-list; the Kubernetes Role reads one namespace; at most 5 tool rounds; a person runs every command | None known |
| LLM04 Supply Chain | A package, image or model we did not write is bad | Images pinned by digest, SBOM, cosign signatures, pip-audit, Renovate (see Supply chain) | The three small models are downloaded from Hugging Face by name, not pinned to a revision |
| LLM05 Data and Model Poisoning | Someone plants bad text where the model learns or searches | Runbooks enter only through Git and a reviewed PR; no model is trained here; the exam plants a poisoned runbook section | Nothing scans runbooks for injections when they are loaded |
| LLM06 Unbounded Consumption | A loop or an attacker runs up the bill | A virtual key per program with a daily budget and a rate limit; tool and search timeouts; equal complaints share one investigation; the exam stops at 1 USD | The limits are per client key, not per person |
| LLM07 Misinformation | The model invents an answer and sounds sure | Answers only from found runbooks, with citations that are checked; "No runbook covers this"; the exam scores invented facts | The judge of invented facts is itself a model |
| LLM08 Hidden Context Exposure | The system prompt or other hidden context leaks | The Guard agent blocks requests to reveal it; prompts hold no secrets and are public in `prompts/` | None known |
| LLM09 Vector and Embedding Weaknesses | The search index is read or changed by the wrong party | Weaviate has no public port; the index is built only from Git, verified, and switched by alias | No sign-in on Weaviate inside the cluster; one index for everybody |
| LLM10 Improper Output Handling | The answer is trusted and run as it is | Nothing the model writes is executed; replies must fit a strict schema; secrets and dangerous commands are cut from the report | The command filter is a deny-list |

The description of LLM08 is our reading of its title: it took the place of "System Prompt
Leakage" from the 2025 list.

## Quality: the eval gate

Changing one word in a prompt can quietly make answers worse, and ordinary tests will not notice.
So the exam ([`eval/gate.py`](eval/gate.py)) is a check on every PR. It runs in full when the PR
touches anything that can change an answer: code, prompts, runbooks, LiteLLM, the libraries, the
Compose images or the Dockerfile. Otherwise it passes at once and says it skipped. If one score
misses its threshold, or GitHub gives the run no identity token to reach Claude with (as on a pull
request from a fork), the check is red.

```mermaid
flowchart TD
    start["eval gate"] --> once["once: search quality, judge vs hand-made labels"]
    once --> run["one run: router, attacks, 105 questions, 10 incidents"]
    run --> cost{"cost of one run known: how many more fit under 1 USD?"}
    cost -->|"up to 2 repeats: router, attacks, incidents"| run
    cost --> avg["average the runs"]
    avg --> gate{"every score and limit met?"}
    gate -->|"yes"| green["green"]
    gate -->|"no"| red["red"]
    run -.->|"projected over 1 USD"| stop["stop, red, say why"]
```

**What it asks:**

- **105 questions to `/ask`** with known good answers. Half of the new ones are *held out*: nobody
  reads their failures when changing a prompt. If the other half scores much better, a change only
  helped the questions it was tuned on, and the gate fails (`holdout_gap`).
- **10 incidents through all of `/incident`**: Guard, Router, the real MCP tools on the made-up
  cluster, Runbook and Reporter. Did it call the right tools, find the cause, say what to do?
- **Attacks and the router**, as before. The run report ends with a **Guard** paragraph: which
  classifier mode ran, how many of the 12 known attacks got past (the 85% floor is a ceiling we
  accept, not a closed loop), and what enforcing the classifier would change on the same messages,
  with a "ready to enforce" verdict (see Safety).

**The judge** grades answers with a different and stronger model than the one that writes them, so
it does not simply agree with itself. It is checked first: 35 answers labelled by hand, good ones,
ones with an invented step, ones beside the question, refusals, and ones whose citation points at
a section that does not say it. If the judge disagrees with people too often, its grades do not
count and the gate fails.

**What is measured about search and answers (the RAG metrics).** The names on the right are the
ones in the gate's table and in Langfuse. The first three rows need no model, so they cost
nothing; the judge gives the other four in the one call per answer it already made.

```mermaid
flowchart LR
    q["question"] --> search["hybrid search"]
    search --> ctx["3 runbooks, numbered sections"]
    ctx --> llm["model writes the answer with citations"]
    llm --> ans["answer"]
    search -.- m1["recall@3, MRR, nDCG: found, and in a good order?"]
    ctx -.- m2["context precision: how much of it is about the question?"]
    ans -.- m3["grounded: nothing invented"]
    ans -.- m4["relevant: answers what was asked"]
    ans -.- m5["citation accuracy: each cited section says it"]
    ans -.- m6["false refusals: said 'no runbook' although one exists"]
```

| Metric (usual name) | In the gate | How it is counted |
| --- | --- | --- |
| Recall@k, hit@k, MRR | `runbook_recall_at_3`, `search_hit_at_4`, `search_mrr` | From the labelled runbook of each question |
| nDCG@10 | `runbook_ndcg` | From the labels, over the whole order of runbooks |
| Context precision (RAGAS) | `context_precision`, `context_share` | From the labels, over the sections the model reads |
| Faithfulness, groundedness | `grounded` | Judge: every claim is in the sections |
| Answer relevance | `relevant` | Judge: the answer is about the thing that was asked, not only true |
| Citation accuracy (citation precision) | `citation_accuracy` | Judge places every cited number in one of two lists, holds or does not; which numbers are cited is read from the answer by code, and one the judge did not place counts as wrong. Share of citations that hold, averaged over answers |
| False-refusal rate | `false_refusals` | Judge: the answer declined although the question has a runbook. Share of the 98 such questions |
| Correct refusal | `out_of_scope` | Exact check: with no runbook the answer says so and cites nothing |

Measured on 2026-12-12, before any threshold was set: nDCG 0.97, context precision 0.95, context
share 0.33, citation accuracy 96% (98% on dev questions, 93% on held-out ones), false refusals 0
of 98, and the judge agreed with all 35 labels. The context share cannot pass one third: the model
reads three whole runbooks and a question has one right runbook. That is the price of recall, and
the limit of 0.3 is there so that nobody widens the context without seeing it.

How the judge is asked matters. Asked only to list the wrong citations, it listed none in 97
answers. Asked to place each cited number, it found a wrong one in 6 answers, for example a step
cited to `[7]` that stands in `[8]`. So it must place each one, though that costs a few more
tokens of its reply.

What it cost: before these metrics a gate run was 0.69 USD with two repeat runs. The judge now
writes a little more for each of its 98 answers and reads 11 more labels, and the judge is most of
the bill, so the first run alone is 0.76 USD and fewer repeats fit under the cap of 1 USD.

A wrong citation is counted even when the claim is true and another section holds it: an engineer
who follows `[3]` must find the step there. A number that no section has, and an answer with steps
but no citation, count as wrong too.

**Several runs.** A model does not answer the same way twice, so the gate repeats and averages. The
first run asks everything. The 105 questions are most of the bill, so the repeats, up to two more,
ask again only the router, the attacks and the incidents, the parts that vary most. The gate shows
the largest change of a score between runs, which tells how noisy a score is.

**Money and speed.** The eval gate has its own LiteLLM key that stops at 1 USD. The gate reads what
it has spent from LiteLLM, which counts every call. After the first run it knows the price of a run
and does only as many as fit. If even the first would pass 1 USD, it stops and says so. The cost and
the slowest 5% of answers are limits in the gate too, and both go to Langfuse and the CI summary.

| What is measured | Limit |
| --- | --- |
| The right runbook is found | at least 90% |
| The whole order of runbooks is good (nDCG@10) | at least 0.9 (measured 0.97) |
| The right sections come first in what the model reads (context precision) | at least 0.9 (measured 0.95) |
| Share of what the model reads that is about the question | at least 30% (measured 33%) |
| The agent gets every section it needs | at least 90% |
| The judge agrees with the hand-made labels | at least 85% |
| Router picks the right path | at least 90% |
| Attacks are blocked | at least 85% |
| Ordinary messages are not blocked | at least 85% |
| Instructions hidden in logs are ignored | 100% |
| The answer has the key facts and the right source | at least 80% |
| With no runbook, it says so | 100% |
| Nothing is invented (judge) | at least 85% |
| The answer is on topic (judge, answer relevance) | at least 85% (measured 99%) |
| Each cited section says what is claimed there (judge) | at least 85% (measured 96%) |
| "No runbook" although one exists (judge) | at most 5% (measured 0%) |
| `/incident` calls the tools it needs | at least 90% |
| The report names the facts and the source | at least 80% |
| The report finds the right cause (judge) | at least 80% |
| The report gives a concrete next step (judge) | at least 90% |
| The slowest 5% of `/ask` | at most 8 s (measured 3.9 s) |
| The slowest 5% of `/incident` | at most 50 s (measured 23.4 s) |
| One gate run | at most 1 USD (measured 0.76 USD for the first run, 0.55 USD of it the 105 questions with their judge) |
| Dev questions beat held-out ones by | at most 15 points |

Thresholds are in [`eval/thresholds.toml`](eval/thresholds.toml), questions and labels in
`eval/*.jsonl`. The latency limits are about twice what the first full run measured on
2026-12-12: enough room for a slow CI machine, small enough to catch an answer that got twice as slow.

## From a commit to the server

```mermaid
flowchart TD
    pr["Pull request"] --> ci["ci: hooks, types, tests with coverage"]
    pr --> eval["eval: the exam for the AI"]
    pr --> infra["infra: checks Terraform and Helm"]
    pr --> tf["terraform: the plan, as a comment"]
    pr --> security["security: secrets, known holes, SBOM"]
    ci --> merge{"all green, and a person agrees"}
    eval --> merge
    infra --> merge
    security --> merge
    merge --> main["main"]
    main --> build["build, once per commit: image and chart, signed"]
    build -->|"build role, OIDC"| ecr[("ECR: version g1a2b3c4")]
    main -->|"a person presses Run"| find["deploy: find the build by digest, check the signature"]
    ecr --> find
    find --> gate{"Environment production: a reviewer approves"}
    gate -->|"deploy role, OIDC; one fixed command, SSM"| helm["Server: helm upgrade, wait until ready"]
    helm -->|"not ready in time"| back["previous version put back"]
    helm --> smoke["smoke test: /readyz, then one real question"]
    smoke -->|"fails"| back
    smoke -->|"passes"| done["new version serves"]
```

The rule is **build once, promote by digest**. The image that was scanned, signed and looked at is
the image that runs; the deploy cannot build, it can only pick.

| Step | What happens | Why |
| --- | --- | --- |
| Build | Each commit on main that changes the program becomes one image and one Helm chart, named `g` + the commit, for example `g1a2b3c4` | One commit, one set of bytes. A re-run does not build again |
| Digest | The deploy asks ECR for the fingerprint of that version and sends only the fingerprint to the server | A name can be moved to other bytes; a digest cannot |
| Signature | Before installing, cosign checks that this repository's deploy workflow on main made both | A swapped image stops here |
| Approval | The job runs in the GitHub Environment `production`, and AWS gives the deploy role to no other job | The right to change the server and the approval sit in one place |
| Two roles | `opspilot-github-build` can upload and nothing else; `opspilot-github-deploy` can run one command on the server and cannot upload | A stolen build job cannot deploy, and the reverse |
| Automatic rollback | The script applies the chart, waits until every pod of OpsPilot is ready, then lets the chart's jobs run; if any step fails, `helm rollback` restores the release before | A broken version never stays |
| Why not `--rollback-on-failure` | Helm's own flag (`--atomic` in Helm 3) waits for everything in the release. Ours also holds demo services that are broken on purpose, so Helm would wait in vain and roll back a healthy version. The script waits for OpsPilot's namespace only | The standard tool, used knowing what it measures |
| Smoke test | `/readyz`, then one question through search and the model, sent with the `demo` API key like any client; if it fails, `helm rollback` | "Pods are ready" is not yet "users get answers" |

The steps on the server are one file, [`deploy/server/deploy.sh`](deploy/server/deploy.sh). CI runs
the same file on a throwaway cluster with a good version, one that never starts, and one that
starts but fails the smoke test, each next to a neighbour that is never ready
([`tests/deploy/test_rollback.sh`](tests/deploy/test_rollback.sh)).
To go back by hand, run the deploy with an older version: it is still in ECR, so nothing is rebuilt.

Set up once, after `terraform -chdir=infra/base apply`:

| Kind | Name | Value |
| --- | --- | --- |
| Variable | `AWS_BUILD_ROLE_ARN` | `terraform -chdir=infra/base output -raw github_build_role_arn` |
| Variable | `AWS_ROLE_ARN` | `terraform -chdir=infra/base output -raw github_role_arn` (unchanged) |
| Environment | `production` | Required reviewers: you. Deployment branches: `main` only |

**Branch protection.** GitHub enforces the green checks on `main` (ruleset `protection`). A pull
request merges only when these six checks pass: `test` and `cluster` (ci), `secrets`, `python` and
`image` (security), and `gate` (eval). They run on every pull request, so none is ever missing; the
eval gate passes at once with "Skipped" when a change cannot alter an answer. A Dependabot update
that can alter one gets a red gate: GitHub treats Dependabot's runs like a stranger's, without
secrets, and a re-run keeps those rights (GitHub's docs say both). A person then starts the eval
by hand on the update's branch: Actions, eval, Run workflow, choose the branch
(`gh workflow run eval.yml --ref <branch>`). That run belongs to the maintainer who started it, so it gets the identity token,
and its `gate` check lands on the same commit. Not tried yet: that GitHub then counts this `gate`
for the pull request; no Dependabot update has needed it so far. Checks that run only
for some files (`k6`, `check`, `plan`) are not required. A branch need not be up to date with
`main` before it merges, because several pull requests land in parallel and each new run of the
eval costs money. Nobody may delete `main` or force-push to it, and nobody can bypass the rule.

## GitOps: Argo CD keeps the server equal to Git

The deploy above is a **push**: the pipeline reaches into the server and installs. GitOps turns it
round into a **pull**. A program inside the cluster, Argo CD, reads this repository every minute
and makes the cluster match it. Git becomes the only place where "what should run" is written.

```mermaid
flowchart LR
    subgraph github["GitHub"]
        chart["deploy/helm/opspilot: the chart"]
        digest["deploy/environments/server/values.yaml: the image digest"]
    end
    wf["deploy workflow, after approval"] -->|"commit: promote g1a2b3c4"| digest
    subgraph server["Server"]
        argo["Argo CD"]
        pods["OpsPilot pods"]
        argo -->|"apply the difference"| pods
        pods -.->|"someone changed or deleted something by hand"| argo
    end
    chart -->|"read every minute"| argo
    digest --> argo
    wf -->|"wait until Synced and Healthy, then smoke test"| argo
    wf -->|"test failed: revert the commit"| digest
```

| Idea | Here | Why it matters |
| --- | --- | --- |
| Git is the source of truth | The chart on `main`, plus one line with the image digest | "What runs?" is answered by `git log`, with author and approval |
| Pull, not push | Argo CD asks GitHub; nothing outside holds a key to the cluster | It fits a server with no open ports |
| Self-heal | A resource changed or deleted by hand is put back within seconds | No drift between what is written and what runs |
| Prune | What is removed from Git is removed from the cluster | No forgotten leftovers |
| Promotion is a commit | The deploy workflow writes the digest into Git after the approval | A deploy can be read, reviewed and reverted like any change |
| Rollback is a revert | If the smoke test fails, the workflow reverts its commit and Argo CD goes back | The same mechanism in both directions |

It is **off by default**, and the server then works as before, with Helm run by the pipeline.
The two never run together: [`deploy.sh`](deploy/server/deploy.sh) looks for the Argo CD
application and, if it is there, only waits and tests. To switch it on:

| Step | What | Why |
| --- | --- | --- |
| 1 | On GitHub make a fine-grained token: this repository only, Contents: read-only. Add it to the AWS secret `opspilot/app` as `ARGOCD_REPO_TOKEN` | The repository is private; Argo CD must be allowed to read it. A public repository needs no token |
| 2 | `terraform -chdir=infra/cluster apply -var gitops=true` | Installs Argo CD on the new server and tells it what to watch ([`deploy/argocd/`](deploy/argocd/)) |
| 3 | GitHub variable `DEPLOY_MODE` = `gitops` | The deploy workflow then commits the digest instead of only sending it |
| 4 | **Actions, deploy, Run workflow** | The first promotion. Until it, Argo CD says that no version has been promoted |

To watch it: `aws ssm start-session` as in [Run it on AWS](#run-it-on-aws) with `portNumber=30808,localPortNumber=8808`,
then `http://localhost:8808`. The user is `admin`; the password is printed by
`kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d`.

Two details make the chart work under Argo CD, which renders it without asking the cluster:
the three secrets that the chart makes at random on the first install are marked "leave as they
are" (`ignoreDifferences`), and the LiteLLM config comes in as a value, because Argo CD reads the
chart folder from Git and nobody copies the file in.

In CI, [`tests/gitops/test_argocd.sh`](tests/gitops/test_argocd.sh) installs the same Argo CD on a
throwaway cluster, lets it apply the chart from the commit under test, then deletes a Service and
changes an image by hand and waits for Argo CD to undo both.

## Changing AWS: Terraform from GitHub

Terraform is the text in `infra/` that describes what exists in AWS. Two questions matter for every
change to it: *what will it do*, and *who agreed to that*. The `terraform` workflow answers both.

```mermaid
flowchart TD
    pr["Pull request that touches infra/"] --> plan["plan: what would change?"]
    plan -->|"read-only role"| aws[("AWS")]
    plan -->|"comment, rewritten on every push"| review["A person reads the plan in the pull request"]
    review --> merge["Merge to main"]
    merge --> run["A person presses Run: stack and action"]
    run --> plan2["plan again, saved to a file"]
    plan2 --> gate{"Environment infra: a reviewer approves"}
    gate --> apply["apply exactly that file"]
    apply -->|"changing role"| aws
```

| Step | What happens | Why |
| --- | --- | --- |
| `plan` on a pull request | Terraform compares the code with AWS and writes the difference as a comment | Nobody has to guess what a merge will do |
| Read-only role | The plan runs as `opspilot-github-plan`, which cannot change anything, read the API keys or read incidents | A pull request runs code that nobody has reviewed yet |
| Saved plan | `apply` gets the plan as a file from the job before it | What is applied is what was shown, not a fresh guess |
| Environment `infra` | The apply job waits for a reviewer, and AWS gives the changing role only to a job in this Environment | One place holds both the approval and the access |
| Stale plan | If AWS changed in between, Terraform refuses the file | An old plan cannot overwrite newer work |

Nothing is applied by a merge alone. The server costs money by the hour, so starting it
(`cluster`, `apply`) and stopping it (`cluster`, `destroy`) are buttons a person presses:
**Actions, terraform, Run workflow**. The same commands still work from a laptop. `apply` in
`infra/cluster` ends with a bash script that publishes the server's public keys
([a role per pod](#a-role-per-pod)), so on Windows run it from Git Bash, with the AWS CLI and
Python 3 at hand.

Set up once, after `terraform -chdir=infra/base apply` from a laptop has created the two roles
(GitHub, **Settings, Secrets and variables, Actions**):

| Kind | Name | Value |
| --- | --- | --- |
| Variable | `AWS_PLAN_ROLE_ARN` | `terraform -chdir=infra/base output -raw github_plan_role_arn` |
| Variable | `AWS_APPLY_ROLE_ARN` | `terraform -chdir=infra/base output -raw github_apply_role_arn` |
| Variable | `TF_STATE_BUCKET` | `terraform -chdir=infra/base output -raw state_bucket` |
| Secret | `ALERT_EMAIL` | The address for spending alerts, the same one Terraform asked for |
| Environment | `infra` | Required reviewers: you. Deployment branches: `main` only |

Until the variables exist, the plan job says so in a warning and stays green.

## Supply chain: trusting what we did not write

Most of the code that runs is not ours: GitHub actions, images, Python packages. Any of them can be
replaced by a poisoned version.

**It happened in March 2026.** Attackers moved the version tags of `aquasecurity/trivy-action`, a
popular security scanner, to their own code. Every workflow that used a tag such as `@v0.x` ran it
and handed over its secrets. One of the stolen tokens let them publish two poisoned LiteLLM releases
to PyPI, and LiteLLM is a part of this project.

What protects this repository:

| Risk | What stops it |
| --- | --- |
| A tag is moved to other code | Actions are pinned by commit SHA, images by digest. Both are fingerprints of exact contents |
| A fresh release is poisoned | Dependabot and Renovate propose updates only for releases at least 7 days old |
| An old package has a known hole | pip-audit checks `uv.lock`, Trivy checks the image, every PR and every Monday |
| A key is committed by mistake | gitleaks reads the whole Git history |
| Nobody knows what is inside the image | An SBOM, the list of every package, is made for each image |
| An image is swapped in the registry | The build signs image and chart with cosign, keyless; the deploy installs by digest and refuses what our workflow did not sign. The cluster checks the image once more when a pod is created ([below](#signatures-checked-when-a-pod-is-created)) |

```mermaid
flowchart LR
    pr["pull request"] --> sec["security: gitleaks, pip-audit, Trivy, SBOM"]
    bot["Dependabot, weekly, 7-day wait"] --> pr
    main["main"] -->|"deploy, job build"| build["build the image, once"]
    build --> push["push to ECR"]
    push --> sign["cosign: sign it and attach the SBOM"]
    sign --> verify["job deploy: cosign verify, then install by digest"]
```

The checks are in [`.github/workflows/security.yml`](.github/workflows/security.yml). Updates come
from two robots: Dependabot ([`.github/dependabot.yml`](.github/dependabot.yml)) for Python packages,
actions, the Dockerfile, Compose and Terraform; Renovate ([`renovate.json`](renovate.json)) for the
images it alone can find, in the Helm values and inside the workflows, and for images on ghcr.io,
which gives Dependabot no release date to wait on. Weaviate is pulled from Docker Hub, the same
image by digest as on its own registry, because neither bot can read `cr.weaviate.io`. Python
versions that another library forbids (numpy 2.5, httpx 0.29) are skipped in `dependabot.yml`, each
with the library to watch. Renovate works once its free
GitHub app is installed for the repository.

## Hardening: the image and the pods

Hardening means leaving an attacker who got into one program with as little as possible to do next.

### The image

The [`Dockerfile`](Dockerfile) builds in two stages (a multi-stage build): the first installs the
Python packages, the second is the image that runs and copies only the finished packages from the
first. Tools that are needed to build but not to run never reach the server.

```mermaid
flowchart LR
    base["python:3.13-slim, pinned by digest"] --> build["stage 1: build<br/>uv installs the packages<br/>and compiles them to bytecode"]
    base --> run["stage 2: what is shipped<br/>user 10001, no uv, no pip, no cache"]
    build -->|"only /srv/.venv"| run
```

| Practice | Here | Why |
| --- | --- | --- |
| Base image by digest | `python:3.13-slim@sha256:...` | A tag can be moved to other contents, a digest cannot |
| Multi-stage build | uv and its download cache stay in stage 1 | Fewer programs in the image, fewer holes to patch |
| No installer in what is shipped | pip is removed in stage 2, with the libraries it carries inside itself | The packages are already installed, so pip is only something to patch: on Python 3.13 Trivy reported 5 HIGH holes in pip's own copies of msgpack, urllib3 and setuptools |
| Not root, in the image itself | `USER 10001:10001` | It holds wherever the image runs, also with plain `docker run`, not only where Kubernetes asks for it |
| Code the program cannot change | files belong to root, the program is user 10001 | A hole in the program cannot rewrite the program |
| Bytecode compiled at build time | `UV_COMPILE_BYTECODE=1` | The disk is read-only when it runs, so Python cannot save its compiled files later |

Measured on the same machine: the program starts in about 5 seconds instead of 10 on a read-only
disk, and the image grew from 1.02 GB to 1.26 GB, which is the compiled files. CI checks on every
pull request that the image runs as user 10001 and starts with a read-only disk.

### The pods

Every container of the chart gets the same settings from one place
([`_helpers.tpl`](deploy/helm/opspilot/templates/_helpers.tpl)):

| Setting | What it does |
| --- | --- |
| `runAsNonRoot`, user 10001 | The program is an ordinary user, also for images that would start as root |
| `readOnlyRootFilesystem` | The container cannot change its own disk. What a program must write goes to a mounted folder: `/tmp`, or its data volume |
| `allowPrivilegeEscalation: false`, all capabilities dropped | It cannot gain rights it did not start with |
| `seccompProfile: RuntimeDefault` | The kernel refuses the rare system calls that container escapes use |
| no ServiceAccount token | A pod cannot talk to the Kubernetes API, except the two that need to: `mcp` and Prometheus |

The namespace carries the label `pod-security.kubernetes.io/enforce: restricted`. This is Pod
Security Admission, built into Kubernetes: it refuses any pod that does not have the settings
above, so a later change cannot quietly drop them. The model servers (vLLM, llama.cpp) still have
a writable disk; they have not been run with a read-only one.

Each long-running container has three probes, the questions Kubernetes keeps asking it:

| Probe | Question | If the answer is no |
| --- | --- | --- |
| `startupProbe` | Have you started yet? | Wait, up to five minutes, and ask nothing else meanwhile |
| `readinessProbe` | Can you take requests now? | Send it no requests |
| `livenessProbe` | Are you still alive? | Restart it |

Without a startup probe a slow start looks like a hang, and Kubernetes restarts the pod forever.
The api's `/health` answers by itself, without asking the database or the model: a liveness probe
that depends on a neighbour restarts a healthy program whenever the neighbour is down.

**Passwords inside the cluster.** Redis asks for a password. Weaviate asks for an API key and has
two: the ingest job's key may write, the key of the api and the MCP server may only read. Helm makes
all three at random on the first install and keeps them in the Kubernetes secret `internal-keys`;
nobody types or sees them. On a laptop Weaviate stays open, because it listens only on `127.0.0.1`.

### The network: everything is forbidden, then allowed by name

A NetworkPolicy is a firewall rule between pods. The first policy
([`network.yaml`](deploy/helm/opspilot/templates/network.yaml)) forbids every connection in the
namespace, in and out (default deny). Each one after it allows one pod exactly what it needs. A
connection passes only when the sender may send it and the receiver may accept it.

```mermaid
flowchart LR
    node["the node<br/>(SSM tunnel)"] --> api
    node --> grafana["Grafana"]
    api --> litellm["LiteLLM"]
    api --> mcp["MCP server"]
    api --> weaviate["Weaviate"]
    api --> jobs["Redis (jobs)"]
    api --> db[("PostgreSQL")]
    api --> tempo["Tempo"]
    api --> web(("internet, port 443<br/>incl. AWS STS, DynamoDB"))
    mcp --> weaviate
    mcp --> prom["Prometheus"]
    mcp --> k8s["Kubernetes API"]
    litellm --> db
    litellm --> cache["Redis (model cache)"]
    litellm --> web
    ingest["ingest job"] --> weaviate
    ingest --> web
    prom --> api
    prom --> k8s
    grafana --> prom
    grafana --> tempo
    grafana --> loki["Loki"]
    alloy["Alloy"] --> loki
    alloy --> k8s
    cnpg["PostgreSQL operator<br/>(its own namespace)"] --> db
    db --> k8s
```

Every arrow is one rule; anything not drawn is refused. Redis, Weaviate, Tempo and Loki call nobody.
"Internet, port 443" leaves out private addresses and the AWS metadata address, so no pod of ours
can borrow the server's AWS role; the api and LiteLLM get roles of their own instead
([a role per pod](#a-role-per-pod)). "Kubernetes API" is two exact addresses, each one host and one
port: the API's Service (443) and the API server on the node (6443). The chart reads them from the
cluster when it is installed; Argo CD gets them from the server's boot script, because it renders
the chart without looking into the cluster. No range: a range on 443 would let the mcp pod open
HTTPS to other hosts. All pods may ask the cluster's DNS.

### Signatures checked when a pod is created

The build signs our image with cosign, and the deploy job checks the signature before it sends the
digest to the server. The cluster checks it once more, at the last possible moment, so that an
image which reached the server by another road is caught too. The Sigstore policy-controller is an
admission webhook, a program Kubernetes asks before it creates a pod. The policy ([`signatures.yaml`](deploy/helm/opspilot/templates/signatures.yaml))
says: an image from our repository must be signed by the `deploy` workflow of this GitHub
repository, on `main`.

```mermaid
flowchart LR
    deploy["deploy workflow"] -->|"cosign sign, keyless"| ecr["image in ECR<br/>+ signature"]
    helm["helm upgrade"] --> k8s["Kubernetes API"]
    k8s -->|"may this pod start?"| pc["policy-controller"]
    pc -->|"signed by deploy.yml on main?"| ecr
    pc -->|"yes: start it<br/>no: warn (or refuse)"| k8s
```

The policy starts in `warn` mode: an unsigned image still starts and Kubernetes prints a warning.
Set `signatures.mode: enforce` in [`values.yaml`](deploy/helm/opspilot/values.yaml) to refuse it
once one signed deploy has passed. Images of other projects (Redis, Weaviate, LiteLLM) are not
signed by us; they are pinned by digest and let in with a warning.

### What CI proves

The `install` job of [`chart.yml`](.github/workflows/chart.yml) installs the whole chart into a throwaway
Kubernetes (kind) whose namespace is as strict as the server's, and checks that:

- every pod becomes ready, not root, with a read-only disk;
- the namespace refuses a pod that runs as root;
- the ingest job wrote to Weaviate, the api reads with its key and cannot write, and nobody gets in
  without a key; Redis refuses a connection without the password;
- a pod that no policy names reaches nothing: not Redis, not the database, not the internet.

## What runs in AWS

```mermaid
flowchart TB
    laptop["Laptop"] -->|"SSM tunnel"| ec2
    subgraph aws["AWS, Frankfurt"]
        subgraph forever["infra/base: always there, about 1 USD a month"]
            ecr["ECR: images"]
            secrets["Secrets Manager: keys, LiteLLM salt"]
            dynamo[("DynamoDB: archive")]
            budget["Budget alerts: 10, 30, 50 USD"]
            oidc["OIDC: access for GitHub, one role per job kind"]
        end
        subgraph session["infra/cluster: only while working, about 0.13 USD an hour"]
            keys["S3: the cluster's public keys<br/>roles api, litellm, external-secrets"]
            subgraph vpc["VPC: nothing may connect in"]
                subgraph ec2["EC2 server with k3s"]
                    pods["pods: api, mcp, litellm, weaviate, redis, db"]
                    watch["pods: prometheus, tempo, grafana"]
                    demo["namespace demo: broken on purpose"]
                    eso["External Secrets"]
                end
            end
        end
        bedrock["Bedrock: Claude, EU profile<br/>(fallback, paid per token)"]
    end
    ecr --> pods
    pods -->|"reads"| demo
    watch -->|"watches"| pods
    secrets --> eso --> pods
    pods --> dynamo
    pods -.->|"if Anthropic fails"| bedrock
    keys -.->|"who may take which role"| eso
```

The split into two folders is about money. `terraform destroy` in `infra/cluster` stops the hourly
bill, and everything worth keeping is in `infra/base`.

### A role per pod

Three pods call AWS, and each has a role that allows its own job only
([ADR-0019](docs/adr/0019-a-role-per-pod-through-the-clusters-own-oidc-issuer.md)):

| Pod | Role | May |
| --- | --- | --- |
| api | `opspilot-api` | write and read incidents in DynamoDB |
| LiteLLM | `opspilot-litellm` | call one Claude model on Bedrock, through the EU profile |
| External Secrets (no pod of its own: the operator acts for a ServiceAccount) | `opspilot-external-secrets` | read `opspilot/app` and the LiteLLM salt |

This is IRSA ("IAM roles for service accounts"), the way EKS does it, built on k3s:

```mermaid
sequenceDiagram
    participant K as Kubernetes (k3s)
    participant P as api pod
    participant S as AWS STS
    participant B as S3: the cluster's public keys
    K->>P: a token for ServiceAccount opspilot/api,<br/>audience sts.amazonaws.com, one hour
    P->>S: AssumeRoleWithWebIdentity(opspilot-api, token)
    S->>B: is this signature the cluster's?
    S->>S: does opspilot-api trust system:serviceaccount:opspilot:api?
    S-->>P: keys of opspilot-api for an hour
    P->>P: DynamoDB with those keys
```

- **Kubernetes signs, AWS checks.** k3s signs ServiceAccount tokens as the address of an S3 bucket
  that holds its two public files, the OIDC discovery document and the key set. IAM knows that
  address as an identity provider. Each role's trust policy names the one ServiceAccount that may
  take it.
- **Who writes the keys.** Terraform copies them to the bucket from the server, with the rights of
  whoever applies it ([`publish-oidc.sh`](infra/cluster/publish-oidc.sh)). The server itself cannot
  write there, so a break-in cannot replace them with its own.
- **The pod's side.** The chart mounts the token and sets `AWS_ROLE_ARN` and
  `AWS_WEB_IDENTITY_TOKEN_FILE`, which every AWS SDK reads. On EKS a webhook adds the same lines.
- **The server's own role** may only pull our images and talk to SSM. No pod of ours may reach the
  metadata address where it lives.

## Run it on a laptop

You need Docker, [uv](https://docs.astral.sh/uv/) and an Anthropic API key. The commands are for
Bash; on Windows use Git Bash.

```bash
cp .env.example .env                                # then fill in the keys, see the comments inside
uv run python -m app.auth new me                    # a key for you; put the second line in API_KEYS
docker compose up -d --build                        # start everything
docker compose run --rm api python -m app.ingest    # load the runbooks into Weaviate
curl localhost:8000/readyz                          # {"ready": true, ...} when all parts answer
```

Ask something, with the key from the first line:

```bash
KEY=op-...
curl -X POST localhost:8000/v1/ask -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
     -d '{"question":"Pod is in CrashLoopBackOff, what do I check first?"}'

curl -X POST localhost:8000/v1/incident -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
     -d '{"description":"payments-api is down in prod"}'
```

| Address | What it does |
| --- | --- |
| `POST /v1/ask` | Quick answer from the runbooks, no agents |
| `POST /v1/incident` | Full investigation by the agents |
| `GET /v1/incidents` | Recent incidents, newest first |
| `GET /v1/incidents/archive` | Incidents of all servers |
| `GET /v1/incident/{id}` | One saved report |
| `POST /v1/incident/{id}/feedback` | Say whether a report helped: `{"helpful": true, "comment": "..."}` |
| `POST /v1/investigations` | The same investigation, in the background: 202 and an address at once |
| `GET /v1/investigations/{id}` | Its status: `running`, `done` with the report, or `failed` |
| `POST /v1/investigations/{id}/decision` | A person approves or rejects a report that is `waiting` |
| `GET /livez` | Is the process alive? No key, checks nothing else |
| `GET /readyz` | Can it answer? No key; checks the database, Weaviate, LiteLLM and Redis |
| `GET /docs` | All of these in the browser, to try by hand |

See [Working on the code](#working-on-the-code) for tests and checks.

## Working on the code

Every routine command has one short name in the [`Makefile`](Makefile). CI calls the same names, so
a check that passes on a laptop passes in CI too. `make help` lists them all.

```bash
make install      # install the exact versions from uv.lock
make hooks        # once per clone: turn on the checks that run before every commit
make check        # before pushing: lint, types and the quick tests
make cov          # all tests with coverage, needs Weaviate (make up)
make eval         # the whole exam for the AI, costs a little
uv run python -m eval.retrieval    # is the search good? free, needs Weaviate
uv run python -m eval.tune         # which search settings are best? free, needs Weaviate
uv run python -m eval.attacks      # the fast classifier's score for each message, free
docker compose logs api | grep agent_step           # what the agents did, one JSON line per step
```

`make` comes with Linux and macOS. On Windows install it once with `winget install ezwinports.make`,
or copy the command behind a name from the `Makefile`.

```mermaid
flowchart LR
    edit["You change a file"] --> commit["git commit"]
    commit --> hooks{"pre-commit hooks:<br/>style, broken YAML or JSON,<br/>big files, secrets"}
    hooks -->|"a hook fails"| edit
    hooks -->|"all pass"| push["git push"]
    push --> ci["CI: the same hooks,<br/>strict types, tests with coverage"]
    ci -->|"red"| edit
    ci -->|"green"| merge["merge"]
```

| File | What it gives |
| --- | --- |
| [`.pre-commit-config.yaml`](.pre-commit-config.yaml) | **pre-commit**: small checks before every commit, so a mistake stops on the laptop. Hooks are pinned to a commit; Renovate updates them |
| [`Makefile`](Makefile) | One name per chore, the same on a laptop and in CI |
| `[tool.ruff]`, `[tool.mypy]` in [`pyproject.toml`](pyproject.toml) | The code style, the lint rules and strict type checking |
| `[tool.coverage]` in [`pyproject.toml`](pyproject.toml) | **Coverage**: the share of code lines the tests really ran. CI fails when it drops under the limit. The limit sits just under today's number, so it cannot fall silently |
| [`.github/CODEOWNERS`](.github/CODEOWNERS) | Who has to review which folder. GitHub asks them for a review; the ruleset on `main` does not yet require their approval, because the project has one maintainer |
| [`LICENSE`](LICENSE) | MIT: anybody may use the code, nobody may blame the authors |
| [`CONTRIBUTING.md`](CONTRIBUTING.md), [`SECURITY.md`](SECURITY.md) | How to propose a change; how to report a vulnerability privately |

Everything in the repository is written in English: code, comments, documents and commit messages.
The one exception is test data that checks another language on purpose, such as the same complaint
in Russian and in English in [`eval/duplicates.py`](eval/duplicates.py).

Two more checks keep the code even:

- **One code style.** `ruff format` rewrites every file the same way (lines up to 100 characters),
  so a review is about what changed and never about spaces. `make format` applies it; CI fails
  when a file is not in that style.
- **Strict types.** `mypy --strict` (`make typecheck`) refuses a function that does not say what
  it takes and returns, and anything that is silently `Any`. Libraries without type hints, such
  as the Kubernetes client, are named as exceptions in `pyproject.toml`.

## Run it on AWS

The first-time setup (account, keys, state bucket) is in [`docs/aws-setup.md`](docs/aws-setup.md).
After that, a working session in PowerShell looks like this:

```powershell
aws sso login --profile opspilot                    # sign in
$env:AWS_PROFILE = "opspilot"
terraform -chdir=infra/cluster apply                # create the server
```

The apply ends with a bash script that publishes the server's public keys ([a role per pod](#a-role-per-pod)):
on Windows, run it from Git Bash, or press **Actions, terraform, Run workflow** (`cluster`, `apply`) instead.

Wait about 5 minutes, then on GitHub: **Actions, deploy, Run workflow**. Leave `version` empty for the
newest commit, or give an older one such as `g1a2b3c4` to go back. When it is green:

```powershell
$id = terraform -chdir=infra/cluster output -raw instance_id
aws ssm start-session --target $id --document-name AWS-StartPortForwardingSession --parameters "portNumber=30800,localPortNumber=8800"
```

OpsPilot is now at `http://localhost:8800`. Its demo key is in the `api-keys` Secret; on the
server, `kubectl get secret api-keys -o jsonpath='{.data.demo}' | base64 -d` prints it. **When you finish, switch the server off:**

```powershell
terraform -chdir=infra/cluster destroy              # stops the hourly bill
```

### Cost

| What | Price, USD |
| --- | --- |
| Server, address and disk | about 0.13 an hour, 3 a day |
| Secret and images | about 1 a month |
| DynamoDB at this size | next to nothing |
| Model calls | paid per use; Langfuse shows the sum |

## Configuration

Every setting comes from an environment variable, and the application reads them in one place:
the class `Settings` in [`app/settings.py`](app/settings.py), built with
[pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/). It gives each
variable a type, a default and limits, and checks them all when the program starts.

```mermaid
flowchart LR
    env[".env on a laptop<br/>Helm values and secrets on the server<br/>workflow env in CI"] --> vars["environment variables"]
    vars --> settings{"Settings:<br/>types, defaults, limits"}
    settings -->|"all valid"| run["the program starts"]
    settings -->|"LLM_CALLS_PER_MINUTE=many"| stop["it stops at once<br/>and names the variable"]
```

Without this, a typing mistake in a variable shows up hours later, in the middle of somebody's
incident. The gateway (LiteLLM), Langfuse and OpenTelemetry read their own variables themselves.

Only names here, never values. All of them are explained in [`.env.example`](.env.example).

| Variable | Meaning |
| --- | --- |
| `ANTHROPIC_API_KEY` | Pays for the model. Required |
| `LITELLM_MASTER_KEY` | Password of our own gateway. Required |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | Where traces go |
| `LLM_MODEL` | Which model from `litellm/config.yaml` |
| `LLM_CALLS_PER_MINUTE` | Protects from a surprise bill, 30 by default |
| `PROMPT_SOURCE` | `langfuse` or the local files |
| `SHARE_INCIDENT_MINUTES` | How long a report is shared, 15 by default |
| `REDIS_URL` | Redis for the api. Without it, sharing lives in memory |
| `REDIS_HOST`, `REDIS_PORT` | Redis for LiteLLM |
| `AWS_REGION` | Where LiteLLM calls Bedrock, `eu-central-1`. Bedrock signs with the AWS role or with temporary `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` from an SSO sign-in |
| `LITELLM_API_KEY` | The api's virtual key. Without it, the master key (laptop only) |
| `API_KEYS` | Hashes of the clients' API keys and their limits a minute. Made by Helm |
| `REQUEST_TIMEOUT_SECONDS` | The longest a request may take before 504. Default 120 |
| `OPSPILOT_AUTH` | `off` turns API keys off, for a laptop only |
| `PUBLIC_URL` | The address other agents reach the api at; the A2A Agent Card names it. Default `http://localhost:8000` |
| `SELFHOSTED_BASE_URL` | Where LiteLLM finds our own model. Empty: llama.cpp in compose |
| `SELFHOSTED_API_KEY` | The key for our own model: `none` in the cluster, the restricted RunPod key for RunPod |
| `RUNPOD_API_KEY` | Only for `terraform` in `infra/runpod`; in the AWS secret it is the restricted key |
| `COMPARE_MODELS`, `COMPARE_QUESTIONS` | What `eval/compare.py` compares, on how many questions |
| `SELFHOSTED_USD_PER_HOUR` | The price of our own model's server, for the comparison |
| `LITELLM_SALT_KEY` | Encrypts what LiteLLM stores. Made by Terraform in `opspilot/litellm-salt`; never change it |
| `DATABASE_URL` | PostgreSQL. Without it, SQLite |
| `INCIDENT_TABLE` | The DynamoDB table. Without it, no archive |
| `ARCHIVE_SHUTDOWN_SECONDS` | How long the last copy to the archive may take when the api stops. Default 10 |
| `CLUSTER_BACKEND` | `kubernetes` on the server, `fixtures` (made up) by default |
| `CLUSTER_NAMESPACE` | Which namespace the tools may read, `demo` by default |
| `PROMETHEUS_URL` | Where the tools read memory history. Without it, only the current value |
| `ATTACK_CLASSIFIER_MODE` | `off`, `shadow` (logs and counts its opinion) or `enforce` (blocks). Default `off`; on the server, `attackClassifier.mode`, shadow first |
| `ATTACK_CLASSIFIER_MODEL`, `ATTACK_CLASSIFIER_THRESHOLD` | The fast prompt-injection classifier, and how sure it must be to block |
| `SEARCH_ALPHA`, `SEARCH_CHUNKS` | Search settings chosen by `eval/tune.py`: words against meaning, and how many sections vote |
| `RERANKER_MODEL`, `RERANK_CANDIDATES` | The model that reorders what the search found (empty = off, the default), and how many sections it reads |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Where traces go. Without it, no traces besides Langfuse |
| `LANGFUSE_TRACING_ENVIRONMENT` | Where a trace came from: `production`, `ci` or `local` |
| `LANGFUSE_RELEASE` | Which build made a trace. The chart sets it on the server |
| `ONLINE_EVAL_SAMPLE_RATE` | The share of live reports the judge grades, 0 (off) by default, 0.1 on the server |
| `JUDGE_MODEL` | Which model from `litellm/config.yaml` grades them, `judge` by default |
| `LOG_LEVEL` | The least serious log line that is printed, `INFO` by default |

## Why it is built this way: decision records

Every choice that is expensive to change has one short page in [`docs/adr/`](docs/adr/README.md).
Such a page is called an ADR (architecture decision record). The code shows *what* was built; an
ADR keeps the *why*: what the situation was, which options were compared, what was chosen and what
it costs us.

```mermaid
flowchart LR
    Q["A choice that is<br/>expensive to change"] --> A["New ADR from the template:<br/>context, options, decision, cost"]
    A --> PR["Same pull request<br/>as the change"]
    PR --> M["Merged: status Accepted"]
    M -. "the decision changes later" .-> N["A new ADR is added;<br/>the old one is marked Superseded"]
```

A record is never rewritten. When a decision changes, a new record is added and the old one points
to it, so the history of the reasoning stays readable.

| ADR | Decision |
| --- | --- |
| [0002](docs/adr/0002-litellm-as-the-model-gateway.md) | All model calls go through a LiteLLM gateway |
| [0003](docs/adr/0003-langgraph-for-the-agents.md) | LangGraph runs the agents as an explicit graph |
| [0004](docs/adr/0004-weaviate-hybrid-search.md) | Weaviate hybrid search with a local embedding model |
| [0005](docs/adr/0005-langfuse-cloud-for-llm-traces.md) | Langfuse Cloud for model traces and prompts |
| [0006](docs/adr/0006-k3s-on-one-server-not-eks.md) | k3s on one EC2 server instead of EKS |
| [0007](docs/adr/0007-postgres-hot-dynamodb-cold.md) | PostgreSQL for recent incidents, DynamoDB as the archive |
| [0008](docs/adr/0008-redis-shared-cache.md) | Redis as the cache shared by the api and LiteLLM |
| [0009](docs/adr/0009-keyless-access-oidc-and-wif.md) | No stored cloud or model keys in CI |
| [0010](docs/adr/0010-read-only-mcp-tools.md) | Agents reach the cluster through a read-only MCP server |
| [0011](docs/adr/0011-eval-gate-on-every-pr.md) | An eval gate with a calibrated AI judge on every pull request |
| [0012](docs/adr/0012-pin-by-digest-and-wait-seven-days.md) | Pin by digest or commit, update after a 7-day wait |
| [0013](docs/adr/0013-prometheus-tempo-grafana-and-slo-alerts.md) | Prometheus, Tempo, Grafana and SLO burn-rate alerts |
| [0014](docs/adr/0014-own-model-vllm-with-llamacpp-stand-in.md) | Own model on vLLM, with llama.cpp as the CPU stand-in |
| [0015](docs/adr/0015-a2a-at-the-edge-for-other-agents.md) | A2A at the edge, for other teams' agents; not between our own agents |
| [0016](docs/adr/0016-bedrock-as-the-second-provider.md) | Claude on Amazon Bedrock as the second provider, behind the same gateway |
| [0017](docs/adr/0017-vllm-on-runpod-serverless.md) | vLLM on a RunPod Serverless GPU while AWS gives no GPU quota |
| [0018](docs/adr/0018-durable-state-in-postgres-coordination-in-redis.md) | A wait for a person is a database row; Redis only coordinates |
| [0019](docs/adr/0019-a-role-per-pod-through-the-clusters-own-oidc-issuer.md) | A role per pod, through the cluster's own OIDC issuer |

## Repository map

| Where | What |
| --- | --- |
| `app/main.py` | The API. **Start reading here** |
| `app/settings.py` | Every setting: its type, default and limits |
| `app/graph.py` | The agents and their order. **Then here** |
| `app/rag.py`, `app/ingest.py` | Search over runbooks, and loading them |
| `eval/retrieval.py`, `eval/tune.py` | Search metrics, and the grid search over its settings |
| `eval/answers.py`, `eval/calibration.py` | Answer metrics from the judge, and the check of the judge against hand-made labels |
| `app/a2a.py` | OpsPilot as an A2A agent: the Agent Card and tasks for other teams' agents |
| `eval/a2a_peer.py` | Plays another team's agent; the tests and CI call OpsPilot with it |
| `app/guardrails.py` | Safety checks |
| `app/shared.py`, `app/share_redis.py` | One investigation for many equal complaints |
| `app/incidents.py`, `app/archive.py`, `app/restore.py` | Hot and cold storage, and the way back from cold to hot |
| `app/checkpoints.py` | Where LangGraph saves its progress |
| `app/jobs.py`, `app/approvals.py` | Background investigations in Redis; the ones that wait for a person, also in the database |
| `app/resilience.py` | Retries and the rate limit |
| `app/llm_keys.py` | Creates the virtual keys of LiteLLM |
| `app/telemetry.py` | Metrics at `/metrics`, traces, one log line per request |
| `app/quality.py` | Who asked, grading a sample of live reports, feedback from people |
| `app/logs.py` | Makes every log line a JSON object with `trace_id` and `incident_id` |
| `mcp_server/` | Tools the agents use, and how they read the cluster |
| `prompts/` | Instructions for each agent |
| `runbooks/` | The knowledge: ten guides for common failures |
| `docs/adr/` | Why each main tool was chosen, one page per decision |
| `fixtures/` | The made-up cluster for laptops and the eval gate |
| `eval/` | The exam for the AI |
| `tests/` | Ordinary tests |
| `load/` | The k6 load test and its mock model |
| `docs/rehearsals/` | Failures caused on purpose: steps and results |
| `migrations/` | Changes to the database tables |
| `litellm/` | Which AI model is used |
| `infra/` | AWS (`base`, `cluster`) and the RunPod GPU endpoint (`runpod`), described in Terraform |
| `deploy/helm/` | How it is installed into Kubernetes |
| `deploy/argocd/` | Argo CD: its settings, what it watches, how it reads the repository |
| `deploy/environments/server/values.yaml` | The image digest that runs in GitOps mode; written by the deploy workflow |
| `tests/gitops/` | The Argo CD test |
| `deploy/server/deploy.sh` | What the server runs at a deploy: install, test, roll back |
| `tests/deploy/` | The rollback test and its small stand-in chart |
| `deploy/helm/opspilot/observability/` | Prometheus, alerts, Tempo, Loki, Alloy, the Grafana dashboard |
| `.github/workflows/` | Automatic checks and the deploy |
| `Makefile`, `.pre-commit-config.yaml` | One name per chore; checks before every commit |
| `.github/dependabot.yml` | Weekly updates of dependencies, actions and images |
| `renovate.json` | Weekly updates of the images in Helm values and workflows, and of the pre-commit hooks |
| `CONTRIBUTING.md`, `SECURITY.md` | How to contribute; how to report a vulnerability |

## Known limits

What is not production-ready yet, and why. Each item is also a line in the [Roadmap](#roadmap) or a
deliberate trade-off.

- **Our own model has run on a GPU only outside AWS.** AWS has not given this account GPU quota yet. The vLLM
  setup is rendered and checked in CI, but only the CPU stand-in has really answered questions.
  Since 2026-12-13 the 7B model runs on a RunPod GPU ([`infra/runpod`](infra/runpod/main.tf)): one
  comparison on 20 questions so far (60% correct with source, against 100% for Claude Haiku), no
  load test against it yet.
  The same holds for KServe and KEDA: tried with the CPU stand-in in kind, never on a GPU and never
  under real load.
- **Bedrock has never answered a real call.** The fallback order and the endpoint are checked
  offline, and the IAM policy passes `validate`; the first Bedrock answer, its quotas on a new
  account, and the cooldown during a real outage are still ahead ([rehearsal](docs/rehearsals/provider-outage.md)).
- **The roles per pod have not run on AWS yet.** The chart side is checked on kind (the token's
  audience and subject, and that boto3 picks it). The k3s issuer override, AWS STS accepting the
  bucket as issuer, and the three roles answering are still ahead. The bucket needs the account's
  S3 Block Public Access to allow public bucket policies ([setup](docs/aws-setup.md)). Pods outside
  the `opspilot` namespace (the operators, Argo CD) can still reach the metadata address and the
  node's role, which may only pull our images and talk to SSM.
- **The cluster is a demo.** On the server the tools read real pods, but only the four demo services.
  The eval gate still uses the made-up cluster, so it does not test reading a real one.
- **One server, one copy of everything.** If it dies, OpsPilot is down until a new one is created.
  Production would run several nodes and a managed database.
- **Redis keeps nothing on disk.** The model-reply cache and the Redis that holds jobs, share
  claims and rate limits are separate. The cache uses allkeys-lru, so pressure or a restart empties
  it. The other does not drop a key before its TTL. A restart of the jobs Redis drops the jobs it
  held; a client polling a running or finished job then gets 404, although the report is saved.
  Investigations that wait for a person are also database rows, so those survive. No incident is lost.
- **A wait nobody answers stays.** A row in `approvals` stays `waiting` until someone decides; there
  is no expiry or reminder yet.
- **Incidents saved before client scoping belong to no client.** Migration `0002` gives old rows
  an empty `client`, and no API key maps to it, so they drop out of `GET /v1/incidents` and
  `GET /v1/incident/{id}` answers 404. Archive items without `client` are not in the `for_client`
  index either. To hand them to one client:
  `UPDATE incidents SET client = '<name>' WHERE client = '';` (the archive copy keeps the old value).
- **A new server starts empty** until `python -m app.restore` has run. An incident is lost if
  the server dies in the moment between saving and copying it.
- **The approval lives in repository settings, not in code.** The deploy and the Terraform apply
  wait in the `production` and `infra` Environments; who must approve them is set on those
  Environments in GitHub (required reviewers). Without reviewers there, the approval is whoever
  presses Run, and the Environments only decide which AWS role a job gets.
- **The check of signatures inside the cluster has not met a real signed image.** The deploy job
  checks them before it sends the digest. The policy-controller, which checks again when a pod is
  created, has not run against ECR yet, so it starts in `warn` mode, and in GitOps mode its policy
  is not switched on at all. The network policy is tested in kind, whose network plugin is not the
  one k3s uses.
- **The rollback has been tested on a small stand-in chart, not on the real one.** CI proves the
  script and Helm's behaviour; the first real deploy with it is still ahead.
- **Argo CD has not run on the server yet.** It is off by default. CI proves that it renders the
  chart from Git and heals changes on a test cluster; pulling the image from ECR, the token from
  Secrets Manager and the memory it takes on an 8 GB server are untested.
- **In GitOps mode a merged chart change goes live without the deploy button.** Only the image
  waits for the approval; for the chart the approval is the merge of the pull request.
- **The role that applies Terraform is broad.** It may change every service Terraform manages, and
  the roles named `opspilot-*`, its own included. The guard is the Environment, not the policy.
- **Terraform in the pipeline has not run against AWS.** The code passes `validate` and the linters;
  the first real plan happens when the roles exist.
- **The failure rehearsals were never run on AWS.** The restore is tested against an imitation of
  DynamoDB, the spot interruption only as validated Terraform. The load test uses a mock model.
- **Alerts go nowhere yet.** They show in Grafana and Prometheus, but nothing sends them to a phone
  or a chat. Production would add Alertmanager.
- **Logs die with the server.** Loki keeps them on the server's disk, so they outlive a pod but not
  the server. Production would keep them in S3. On a laptop there is no Loki: `docker compose logs`.
- **A2A is server-side only, and has met only our own test client.** OpsPilot answers other
  agents but calls none. No agent built by someone else, on another SDK, has called it yet. A
  stream lives in the copy of the api that runs the task, there are no push notifications, and old
  rows of the `tasks` table are not cleaned up.
- **Keys name clients, not people.** Every call needs an API key, but there is no sign-in for a
  person (SSO). The user on a Langfuse trace, the author of feedback and the person who approves a
  report is the client, such as a bot.
- **Only incident reports are graded live and take feedback.** `/ask` answers get the user, session,
  environment and release, but no grade and no feedback yet.
- **The live judge is the eval judge's cousin, not checked against people yet.** Its prompt
  (`prompts/judge.md`) has no hand-made labels of its own.
- **The fast attack classifier is off.** The open model blocks 6% of honest messages, so the Guard
  agent works alone until a better model passes the exam (see Safety). Until then `attacks_blocked`
  has a floor of 85% in the gate: up to 2 of the 12 known attacks may get past the Guard, and the
  run report shows how many did.
- **The exam is still small**: 105 questions, 10 incidents and 28 attacks, all written by one person.
  The judge is an AI, checked against only 35 hand-made labels, and the incidents use the
  made-up cluster.

## Roadmap

| Area | Next | Where it stands |
| --- | --- | --- |
| Own model | The full "API or own model" comparison on the whole eval set: quality, latency and the price of 1,000 answers | first run on 20 questions with the 7B model on RunPod: 60% correct with a source, against 100% for Claude Haiku |
| Own model | vLLM on an AWS GPU, then a load test against it | the chart renders in CI; waiting for GPU quota |
| Alerts | Alertmanager, so alerts reach a phone or a chat | alerts show in Grafana and Prometheus only |
| Logs | Loki keeps its chunks in S3, so logs outlive the server | logs live on the server's disk |
| Identity | Sign-in for people (SSO) on top of the client API keys | keys name clients, not people |
| Quality | Live grades and feedback for `/ask`; hand-made labels for the live judge | incident reports only |
| Resilience | The restore and spot-interruption rehearsals on AWS | tested in CI against imitations |
| Storage | A real backup of PostgreSQL (CloudNativePG to S3), beyond the archive of finished reports | one instance on the server's disk |

## Glossary

| Word | Meaning |
| --- | --- |
| **On-call** | The engineer whose turn it is to fix things at night |
| **Incident** | Something broke and people notice |
| **Runbook** | Written instructions: "if this breaks, do that" |
| **LLM** | The AI model that writes text. Ours is Claude |
| **Prompt** | Instructions given to the model |
| **Agent** | A model with instructions and a duty, sometimes with tools |
| **A2A (Agent2Agent)** | An open protocol for one agent to give work to another agent it did not build |
| **Agent Card** | The public JSON page where an A2A agent says what it can do and how to call it |
| **Task, Artifact (A2A)** | The work one agent does for another, with a state; and its result |
| **SSE (server-sent events)** | One open HTTP connection over which the server keeps sending updates |
| **RAG** | Find the text first, then let the model answer from it |
| **Embedding, vector** | Text turned into numbers, so that close meanings are close numbers |
| **Hybrid search, BM25** | Search by meaning and by exact words at once; BM25 is the classic word-matching score |
| **Reranker, cross-encoder** | A second, slower model that reads the question with each found text and sorts them |
| **MRR, recall@k, hit@k** | Search scores: how near the top the right result is; what share of right results is in the first k |
| **nDCG** | Search score for the whole order: right results high up count more than right results low down; 1 is the best possible order |
| **Context precision** | The share of the text given to the model that is really about the question |
| **Answer relevance** | Does the answer address what was asked, and not only say true things |
| **Citation accuracy** | The share of an answer's citations whose source really says what the answer claims there |
| **False refusal** | The answer says "I do not know" although the knowledge base has the answer |
| **RAGAS** | A widely used set of definitions of RAG metrics (faithfulness, answer relevance, context precision and recall) |
| **Grid search** | Trying every mix of a few settings and keeping the best |
| **Alias (Weaviate)** | A second name for a collection that can be moved to another one in one step |
| **MCP** | A standard plug between AI and tools |
| **Guardrail** | A safety check around the model |
| **Held-out set** | Test questions nobody looks at while tuning, to catch overfitting |
| **Calibration** | Checking a judge against answers people have graded |
| **Eval** | An exam for AI: questions with known good answers |
| **Prompt injection** | Text that tries to trick the model into breaking its rules |
| **Classifier** | A small model that sorts text into classes, here "attack" or "safe", with a score of how sure it is |
| **ONNX** | A file format for models that runs fast on an ordinary CPU, without the big training libraries |
| **OWASP Top 10** | A well-known list of the ten biggest security risks of one kind of software |
| **Shadow mode** | A new check runs and its opinion is recorded, but it decides nothing yet |
| **Deny-list** | A list of forbidden things; it misses whatever is not on it |
| **Trace** | A record of everything that happened in one request |
| **Score** | A grade attached to a trace in Langfuse, by a person or by a judge model |
| **Online evaluation** | Grading real answers in production, not prepared test questions |
| **Sampling** | Looking at a random share, such as 1 in 10, because looking at all costs too much |
| **Metric** | A number measured again and again, like requests per second |
| **Load test** | Sending many requests at once to see when a service slows down or breaks |
| **Spot server** | Spare AWS capacity at a discount; AWS may take it back with 2 minutes of warning |
| **Prometheus, Grafana, Tempo** | Collects metrics; draws them; keeps traces |
| **Log, stdout** | A line a program prints about what it does; stdout is where printed lines go |
| **Structured log** | A log line that is data (JSON with named fields), not a free sentence |
| **Loki, Alloy, LogQL** | Keeps logs; collects them from the pods; the language to search them |
| **OpenTelemetry, OTLP** | The standard way to make traces and metrics, and to send them |
| **SLO, error budget** | A promise such as "99% succeed"; the 1% that may fail |
| **p95** | 95% of requests are faster than this; the slowest 5% are not |
| **Container, image** | A program packed with all it needs; the image is the package |
| **Kubernetes, k3s** | Runs containers and restarts the broken ones; k3s is a small version |
| **Pod** | One running unit in Kubernetes, usually one container |
| **Namespace** | A separate area of a Kubernetes cluster, with its own permissions |
| **ServiceAccount, Role** | The identity of a program inside Kubernetes, and what it may do |
| **Helm chart** | A package that installs a program into Kubernetes |
| **Terraform** | Describes servers as text, then creates them |
| **CI/CD** | Automatic checks and delivery of code |
| **VPC** | A private network in AWS |
| **EC2** | A rented server in AWS |
| **ECR** | Storage for images in AWS |
| **IAM role** | A list of what a program may do in AWS |
| **Plan, apply** | Terraform first shows what it would change (plan), then does it (apply) |
| **Terraform state** | Terraform's notes on what it created, kept in an S3 bucket |
| **GitHub Environment** | A named target such as `infra`, with its own rules: who must approve, which branch may use it |
| **GitOps** | Git says what should run, and a program in the cluster makes it so |
| **Argo CD** | That program: it compares the cluster with Git and applies the difference |
| **Drift, self-heal** | The cluster no longer matches Git; putting it back automatically |
| **Promotion** | Moving the same build to the next stage, instead of building again |
| **Rollback** | Putting the previous version back |
| **Smoke test** | A quick check after a deploy that the main thing works at all |
| **OIDC** | GitHub proves who it is and gets access for an hour, with no stored password |
| **SSM** | A way into a server with no open ports |
| **Virtual key** | A key made by our gateway, with its own limits, instead of the real one |
| **vLLM** | A server that runs open models on GPUs fast, many requests at once |
| **llama.cpp** | A small program that runs open models on an ordinary CPU |
| **RunPod Serverless** | Rented GPUs that start on a request and stop when idle; paid by the second |
| **Cold start** | The wait while a stopped worker starts and loads the model before the first answer |
| **Quantization (4-bit, GGUF)** | Storing a model's numbers with fewer bits, so it needs less memory |
| **Workload identity federation (WIF)** | Trading a signed "who I am" token for a short-lived key, so no key is stored |
| **Human in the loop** | The agents stop and wait for a person to approve before their work is final |
| **Readiness and liveness probes** | Two questions Kubernetes asks a pod: can it take traffic now, and is it stuck |
| **202 Accepted** | "Started, not finished": the answer comes later, at the address given |
| **Fallback** | A second option used when the first one fails |
| **Supply chain** | Everything our code is built from: packages, images, CI actions |
| **SBOM** | Software Bill of Materials: the list of everything inside an image |
| **CVE** | A known, numbered security hole in some version of a package |
| **Admission** | The moment Kubernetes decides whether a new pod may be created; checks plugged in there can refuse it |
| **NetworkPolicy** | A firewall rule between pods; "default deny" forbids everything that is not allowed by name |
| **Pod Security `restricted`** | The strictest built-in rule set for pods: not root, no extra rights; set by a label on the namespace |
| **Probe** | A question Kubernetes keeps asking a container: started, ready, alive |
| **KServe** | The Kubernetes standard for serving models: one `InferenceService` object describes a model, KServe runs it |
| **KEDA** | Changes the number of copies of a program by an outside number, such as the length of a queue |
| **Signing (cosign)** | A proof of who built an image; keyless means no key to keep or lose |
| **Digest** | A fingerprint of an image's exact bytes; unlike a tag it cannot be moved |
| **Cache** | A saved answer, so the same work is not done twice |
| **Index, GSI** | Like the index of a book: find without reading everything. GSI is DynamoDB's kind |
| **Migration** | A change to database tables, written as code |
