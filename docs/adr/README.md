# Architecture decision records

An architecture decision record (ADR) is one short page per decision that is expensive to change:
what the situation was, which options were on the table, what was chosen and what it costs us. The
code shows *what* was built; these pages keep the *why*, so nobody has to guess it a year later.

Each record follows the same layout ([template](0000-template.md)), after Michael Nygard's original
format. A record is never rewritten when the decision changes: a new record is added and the old one
gets the status "Superseded by ADR-NNNN".

| ADR | Decision | Status |
| --- | --- | --- |
| [0001](0001-record-architecture-decisions.md) | Record decisions as ADRs in the repository | Accepted |
| [0002](0002-litellm-as-the-model-gateway.md) | All model calls go through a LiteLLM gateway | Accepted |
| [0003](0003-langgraph-for-the-agents.md) | LangGraph runs the agents as an explicit graph | Accepted |
| [0004](0004-weaviate-hybrid-search.md) | Weaviate hybrid search with a local embedding model | Accepted |
| [0005](0005-langfuse-cloud-for-llm-traces.md) | Langfuse Cloud for model traces and prompts | Accepted |
| [0006](0006-k3s-on-one-server-not-eks.md) | k3s on one EC2 server instead of EKS | Accepted |
| [0007](0007-postgres-hot-dynamodb-cold.md) | PostgreSQL for recent incidents, DynamoDB as the archive | Accepted |
| [0008](0008-redis-shared-cache.md) | Redis as the cache shared by the api and LiteLLM | Accepted |
| [0009](0009-keyless-access-oidc-and-wif.md) | No stored cloud or model keys in CI: OIDC and workload identity federation | Accepted |
| [0010](0010-read-only-mcp-tools.md) | Agents reach the cluster through a read-only MCP server | Accepted |
| [0011](0011-eval-gate-on-every-pr.md) | An eval gate with a calibrated AI judge on every pull request | Accepted |
| [0012](0012-pin-by-digest-and-wait-seven-days.md) | Pin by digest or commit, update after a 7-day wait | Accepted |
| [0013](0013-prometheus-tempo-grafana-and-slo-alerts.md) | Prometheus, Tempo, Grafana and SLO burn-rate alerts | Accepted |
| [0014](0014-own-model-vllm-with-llamacpp-stand-in.md) | Own model on vLLM, with llama.cpp as the CPU stand-in | Accepted, GPU part not yet run |
| [0015](0015-a2a-at-the-edge-for-other-agents.md) | A2A at the edge, for other teams' agents; not between our own agents | Accepted |
| [0016](0016-bedrock-as-the-second-provider.md) | Claude on Amazon Bedrock as the second provider, behind the same gateway | Accepted, not yet run on AWS |
| [0017](0017-vllm-on-runpod-serverless.md) | vLLM on a RunPod Serverless GPU while AWS gives no GPU quota | Accepted, applied |
| [0018](0018-durable-state-in-postgres-coordination-in-redis.md) | A wait for a person is a database row; Redis only coordinates | Accepted |
| [0019](0019-a-role-per-pod-through-the-clusters-own-oidc-issuer.md) | A role per pod, through the cluster's own OIDC issuer | Accepted, not yet run on AWS |

To add one: copy the template, take the next number, fill it in, add a row here, and send it in the
same pull request as the change it explains.
