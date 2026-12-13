# ADR-0002: All model calls go through a LiteLLM gateway

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

The api, the eval gate and the model comparison all call language models. We wanted to be able to
swap the model (a cheaper Claude, our own model on vLLM) without touching code, to cap what each
program may spend, and to see every call in one place.

## Options

1. **Call the provider's SDK directly.** Simplest, but the provider is baked into the code, every
   program holds the real key, and budgets and fallback have to be written by hand.
2. **A managed gateway** (for example Amazon Bedrock, or a hosted router). Less to run, but ties
   the project to one cloud or adds a paid third party, and cannot front our own model as easily.
3. **LiteLLM proxy, self-hosted.** Open source, one OpenAI-compatible endpoint in front of any
   provider, with virtual keys, budgets, rate limits, retries, fallback, caching and Langfuse
   callbacks built in.

## Decision

Option 3. Programs call a model by an alias (`fast`, `fast-backup`, `judge`, `selfhosted`) defined
in [`litellm/config.yaml`](../../litellm/config.yaml). Programs never hold the master key; each
gets a virtual key with its own models, daily budget and rate limit
([`app/llm_keys.py`](../../app/llm_keys.py)).

## Consequences

- Swapping a model is a one-line change in a config file, and the eval gate measures the effect.
- A leaked app key is limited to 5 USD a day; the eval key stops at 1 USD per run, enforced by the
  gateway and not by our code.
- One more service to run, and it needs PostgreSQL for keys and spend.
- The gateway is itself a supply-chain risk: two LiteLLM releases on PyPI were poisoned in March
  2026. We run its image pinned by digest and a few days behind (ADR-0012).
- Fallback today stays inside one provider (Anthropic). A second provider is the next step.
