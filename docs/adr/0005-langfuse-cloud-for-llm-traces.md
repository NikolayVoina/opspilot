# ADR-0005: Langfuse Cloud for model traces and prompts

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

For every model call we need the prompt, the answer, the tokens, the cost and which agent made it.
Ordinary tracing (ADR-0013) shows timing but not this. We also want prompts to have versions and
eval runs to be comparable over time.

## Options

1. **Only logs.** Free, but nothing to search, compare or chart.
2. **Langfuse, self-hosted.** Open source and all data stays with us, but it needs its own
   PostgreSQL, ClickHouse, Redis and object storage: more than the 8 GB server can carry.
3. **Langfuse Cloud (EU region), free Hobby plan.** The same product, nothing to run.
4. **LangSmith.** Closest fit to LangGraph, but closed source with no self-hosting on a free plan.

## Decision

Option 3. LiteLLM sends every model call through its `langfuse` callback, the api adds the trace of
each incident, prompts are managed in Langfuse with the label `production`
([`app/prompts.py`](../../app/prompts.py)), and the eval gate records its scores there.

## Consequences

- Nothing to operate, and the move to self-hosting later is a change of host and keys only, since
  the product is the same.
- Prompts and answers leave our infrastructure. Presidio hides personal data and secrets before the
  model call ([`app/guardrails.py`](../../app/guardrails.py)), so they are hidden in traces too.
  Where data must not leave the company's own infrastructure, option 2 is the choice.
- Prompts live in two places: files in `prompts/` (reviewed in pull requests) and Langfuse.
  `PROMPT_SOURCE` picks one, and the files are the fallback when Langfuse cannot be reached.
- The Hobby plan has limits on events and retention; enough at the current volume, and the first
  thing to upgrade when traffic grows.
