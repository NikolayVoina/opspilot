# ADR-0014: Own model on vLLM, with llama.cpp as the CPU stand-in

- **Status:** Accepted. The GPU part is written and rendered in CI but has never run on a GPU.
- **Date:** 2026-12-12

## Context

"API or our own model?" should be answered with numbers: quality, speed and the price of 1,000
answers. That needs an open model served behind the same gateway (ADR-0002). AWS refused this new
account's GPU quota twice, so for now no GPU can be rented.

## Options

1. **vLLM.** The usual production server for open models on GPUs: continuous batching serves many
   requests at once, and it speaks the OpenAI API.
2. **Ollama.** Easiest to start; made for one user on one machine, not for throughput.
3. **Hugging Face TGI.** Comparable to vLLM, with a smaller share of current deployments.
4. **llama.cpp.** Runs quantized (GGUF) models on an ordinary CPU. Slow, but needs no GPU.
5. **KServe on top of vLLM.** Adds autoscaling and canary rollout; it needs more cluster than one
   8 GB server and is tracked as its own item.

## Decision

vLLM with a 4-bit Qwen 2.5 7B for a GPU node, and llama.cpp with Qwen 2.5 1.5B on the CPU as the
stand-in, both behind the one alias `selfhosted` and both switched off by default
([`templates/selfhosted.yaml`](../../deploy/helm/opspilot/templates/selfhosted.yaml)).
[`eval/compare.py`](../../eval/compare.py) asks both models the same questions.

## Consequences

- The path (gateway alias, service, comparison) is proven end to end with the CPU model.
- The first comparison shows only that a 1.5B model on a CPU is too weak for this job (20% correct
  against 100% for Claude Haiku). It says nothing yet about a 7B model on a GPU.
- An own model is paid per hour whether busy or idle, so its price per answer depends on traffic.
  At this project's traffic the API is far cheaper.
- When GPU quota arrives, the vLLM settings (memory, context length, quantization) will need a
  first real run before any number from it is trusted.
