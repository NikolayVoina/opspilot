# ADR-0017: vLLM on a RunPod Serverless GPU while AWS gives no GPU quota

- **Status:** Accepted. Applied 2026-12-13: the model answered, cold start 117 s, warm 0.8 s.
- **Date:** 2026-12-13

## Context

ADR-0014 chose vLLM for our own model, on a GPU node of the cluster. AWS refused this new
account's GPU quota (an appeal is open), and no amount of money gets around a quota of zero. The
comparison "API or our own model?" still needs a 7B model on a real GPU. Traffic is a few
questions an hour, so a GPU that runs all the time would cost far more than it does.

## Options

1. **SageMaker real-time endpoints.** AWS, but its own quotas, which are also zero for new accounts.
2. **Bedrock.** Open models paid per token with no quota, but it is not our own serving: no vLLM,
   no settings to tune, nothing to show about running a model.
3. **A RunPod Pod** (a rented GPU container). The plain vLLM image as in the chart, but it bills
   every hour it exists, and starting and stopping it is a manual or scripted chore.
4. **A RunPod Serverless endpoint** with RunPod's vLLM worker. Workers start on the first request,
   stop after 5 idle minutes, and bill by the second while they run. A queue holds requests during
   a cold start.
5. **Modal, Lambda Cloud.** Modal is its own Python SDK instead of containers; Lambda rents whole
   servers from about 1 USD an hour and often has no small cards.

## Decision

Option 4, as code: [`infra/runpod`](../../infra/runpod/main.tf) with RunPod's own Terraform
provider. The worker image `runpod/worker-v1-vllm` wraps the same vLLM version (0.34.0) and the
same model settings (Qwen 2.5 7B AWQ, 8,192 tokens of context) as the chart, pinned by digest. It
runs on an L4-class 24 GB card (about 0.75 USD an hour while a worker runs), at most one worker,
none when idle. LiteLLM reaches it under the same alias `selfhosted`, with an API key restricted to
this one endpoint; the key that can create endpoints stays with Terraform on the laptop.

## Consequences

- Nothing in the application changes: only where `selfhosted` points.
- Idle costs nothing; the price per answer now depends on how busy a worker is while it runs.
- The first request after an idle spell waits for a cold start (image, model download, load):
  117 s on the first run. Fine for the comparison and for batch work, not for an on-call user in a hurry.
- vLLM's own `/metrics` (queue length, KV cache use) is not reachable through RunPod's queue, so
  KEDA scaling from ADR-0014's design does not apply here; RunPod scales on queue delay instead.
- When AWS grants the quota, the chart's `gpu_enabled` path is unchanged and still the target for
  production; this endpoint can be switched off with `workers_max = 0` or destroyed.
