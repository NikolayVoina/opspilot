# Security policy

## Reporting a vulnerability

Please do not open a public issue or pull request for a security problem.

Report it privately on GitHub instead: **Security → Report a vulnerability** on this repository
(private vulnerability reporting). Say what is affected, how to reproduce it, and what an attacker
could do with it. We aim to acknowledge a report within a few working days, agree on a fix and a
date, and credit the reporter in the advisory unless they prefer otherwise.

## Supported versions

Only the newest commit on `main` is supported. Fixes are not backported.

## Scope

| In scope | Out of scope |
| --- | --- |
| The API and agents (`app/`), the MCP server (`mcp_server/`), prompts and guardrails | The services in the `demo` namespace (`deploy/helm/opspilot/templates/demo.yaml`): they are broken on purpose |
| The Helm chart, Argo CD settings and Terraform (`deploy/`, `infra/`) | Third-party services we call (Anthropic, Amazon Bedrock, RunPod, Langfuse): report to their owners |
| The CI and deploy workflows (`.github/workflows/`) | Findings that need an already compromised AWS account or cluster admin |

Prompt injection that makes an agent do something its tools allow is in scope; the tools are
read-only by design, so the interesting finding is one that gets past that (see
[Safety](README.md#safety)).
