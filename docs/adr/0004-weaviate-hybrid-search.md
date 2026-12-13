# ADR-0004: Weaviate hybrid search with a local embedding model

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

Answers must come from the team's runbooks, so the right runbook section has to be found first
(RAG). Operations text is full of exact tokens such as `CrashLoopBackOff`, `OOMKilled` or
`exit code 137`. Search by meaning alone (vectors) often misses such tokens; search by words alone
(BM25) misses a question phrased differently from the runbook.

## Options

1. **pgvector in the PostgreSQL we already run.** One service fewer. Hybrid search has to be put
   together by hand from full-text search and vectors.
2. **A hosted vector database** (Pinecone and similar). Nothing to run, but a paid outside service
   holding internal runbooks.
3. **Weaviate, self-hosted.** Open source, with hybrid search (BM25 and vectors fused in one query)
   built in.
4. **OpenSearch.** Strong hybrid search, but heavy for an 8 GB server.

## Decision

Option 3, with `alpha=0.5` (words and meaning weigh the same). Embeddings are made inside our own
process by `BAAI/bge-small-en-v1.5` through fastembed ([`app/rag.py`](../../app/rag.py)), so
searching calls no paid API and sends no runbook text outside. Runbooks are cut at each `##`
heading, so one chunk is one complete instruction.

## Consequences

- Search quality is measured, not assumed: the eval gate requires the right runbook among the top
  results at least 90% of the time ([`eval/retrieval.py`](../../eval/retrieval.py)).
- One more stateful service to run and to pin.
- `bge-small` is an English model. Runbooks are in English; questions in other languages search
  worse. A multilingual model would be the change to make, and the eval would show its effect.
- With ten runbooks any store would do. The choice is about the search method, not about scale.
