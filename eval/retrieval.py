"""python -m eval.retrieval: does the right runbook come back for each golden question?

Standard search metrics, each from 0 to 1, counted from the runbooks labelled as right:
- hit@k: is a right result among the first k?
- recall@k: what share of all the right results is among the first k?
- MRR (mean reciprocal rank): 1 when the first right result is at the top, 1/2 when it is
  second, 1/3 when third, 0 when it is missing; averaged over the questions.
- nDCG@k (normalized discounted cumulative gain): the quality of the whole order. Every right
  result adds a gain that shrinks the lower it stands (1 / log2(place + 1)); the sum is divided
  by the sum of the best possible order, so 1 means every right result is above every wrong one.
- context precision: how much of what the model is given is about the question. Two forms, both
  as in RAGAS: the plain share of right sections (`context_share`), and the average precision
  (`context_precision`), which also asks that the right sections come before the noise.
"""

import json
import math
from collections.abc import Callable
from pathlib import Path
from statistics import mean
from typing import Any

from app.rag import CHUNKS, Chunk, load_chunks, retrieve, retrieve_runbooks, vote

DATASET = Path(__file__).parent / "golden.jsonl"
INCIDENTS = Path(__file__).parent / "incidents.jsonl"
NDCG_K = 10


def load_dataset() -> list[dict[str, Any]]:
    return [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines()]


def reciprocal_rank(relevant: set[str], ranked: list[str]) -> float:
    return next((1 / n for n, item in enumerate(ranked, 1) if item in relevant), 0.0)


def recall_at(k: int, relevant: set[str], ranked: list[str]) -> float:
    return len(relevant & set(ranked[:k])) / len(relevant)


def ndcg_at(k: int, relevant: set[str], ranked: list[str]) -> float:
    """Each item is right or wrong (gain 1 or 0). `ranked` holds each item once."""
    gain = sum(1 / math.log2(n + 1) for n, item in enumerate(ranked[:k], 1) if item in relevant)
    ideal = sum(1 / math.log2(n + 1) for n in range(1, min(k, len(relevant)) + 1))
    return gain / ideal


def average_precision(right: list[bool]) -> float:
    """RAGAS context precision: precision@n at every right place n, averaged over those places.
    1 when all the right items come first; 0 when there is none."""
    found, total = 0, 0.0
    for n, ok in enumerate(right, 1):
        if ok:
            found += 1
            total += found / n
    return total / found if found else 0.0


def context_scores(relevant: set[str], context: list[Chunk]) -> tuple[float, float]:
    """Average precision and the plain share of right sections in what the model reads."""
    right = [c.source in relevant for c in context]
    return average_precision(right), (sum(right) / len(right) if right else 0.0)


def cases(split: str | None = None) -> list[tuple[str, str, set[str]]]:
    """Id, query and the runbooks that answer it: golden questions, then whole incidents."""
    found = [
        (i["id"], i["question"], {i["source"]})
        for i in load_dataset()
        if i["source"] and split in (None, i["split"])
    ]
    if split in (None, "dev"):
        lines = INCIDENTS.read_text(encoding="utf-8").splitlines()
        for n, case in enumerate(map(json.loads, lines), 1):
            found.append((f"incident{n}", case["query"], set(case["sources"])))
    return found


def score_runbooks(
    ranked: Callable[[str], list[str]], split: str | None = None, files: int = 3
) -> dict[str, Any]:
    """How well a search orders whole runbooks. `ranked` gives file names, best first."""
    results = [(relevant, ranked(query)) for _, query, relevant in cases(split)]
    return {
        "runbook_mrr": round(mean(reciprocal_rank(*r) for r in results), 3),
        "runbook_recall@1": round(mean(recall_at(1, *r) for r in results), 3),
        f"runbook_recall@{files}": round(mean(recall_at(files, *r) for r in results), 3),
        # Over every runbook that got a vote, not only the three the model reads.
        "runbook_ndcg": round(mean(ndcg_at(NDCG_K, *r) for r in results), 3),
    }


def score(k: int = 4) -> dict[str, Any]:
    """Questions with `source: null` are out of scope and are not scored here."""
    items = [i for i in load_dataset() if i["source"]]
    ranks, misses, noisy = [], [], []
    contexts: list[tuple[float, float]] = []
    for item in items:
        files = [c.source for c in retrieve(item["question"], k)]
        read = retrieve_runbooks(item["question"])
        contexts.append(context_scores({item["source"]}, read))
        if item["source"] not in {c.source for c in read}:
            noisy.append(item["id"])
        if item["source"] in files:
            ranks.append(files.index(item["source"]) + 1)
        else:
            misses.append(item["id"])
    return {
        "questions": len(items),
        "hit@1": round(ranks.count(1) / len(items), 3),
        f"hit@{k}": round(len(ranks) / len(items), 3),
        "mrr": round(sum(1 / r for r in ranks) / len(items), 3),
        "misses": misses,
        # What the agents and /ask actually read: whole runbooks, not single sections.
        "runbook_misses": noisy,
        "context_precision": round(mean(c[0] for c in contexts), 3),
        "context_share": round(mean(c[1] for c in contexts), 3),
    } | score_runbooks(lambda query: vote(retrieve(query, CHUNKS)))


def score_incidents(
    search: Callable[[str], list[Chunk]] = retrieve_runbooks,
) -> dict[str, Any]:
    """What share of the sections an incident needs does the search bring back?"""
    sections = {(c.source, c.section) for c in load_chunks()}
    recalls, missing = [], []
    for line in INCIDENTS.read_text(encoding="utf-8").splitlines():
        case = json.loads(line)
        needed = {s for s in sections if s[0] in case["sources"]}
        lost = needed - {(c.source, c.section) for c in search(case["query"])}
        recalls.append(1 - len(lost) / len(needed))
        missing += sorted("#".join(s) for s in lost)
    return {
        "incidents": len(recalls),
        "section_recall": round(sum(recalls) / len(recalls), 3),
        "missing": missing,
    }


if __name__ == "__main__":
    print(json.dumps(score() | score_incidents(), indent=2))
