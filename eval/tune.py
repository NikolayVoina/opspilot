"""python -m eval.tune: which search settings find the right runbook most often?

It tries every mix of three settings (a grid search):
- alpha: how much the search trusts meaning (vectors) over exact words (BM25), from 0 to 1;
- chunks: how many of the best sections vote for their runbook;
- reranker: on or off.
The best mix is picked on the dev questions and then checked on the held-out ones, which the
choice never saw, so a lucky fit shows up as a gap. Free: every model runs inside this program.
"""

import os
import time
from pathlib import Path
from statistics import median
from typing import Any

from app import rag
from app.settings import get_settings
from eval.retrieval import cases, score_runbooks

ALPHAS = (0.0, 0.25, 0.5, 0.75, 1.0)
CHUNKS = (4, 8, 12, 20)
Setting = tuple[float, int, bool]  # alpha, chunks, reranker


class Searches:
    """Every search is done once and reused, since settings share most of their work."""

    def __init__(self) -> None:
        self.found: dict[tuple[str, float], list[rag.Chunk]] = {}
        self.scores: dict[tuple[str, rag.Chunk], float] = {}
        self.seconds: dict[bool, list[float]] = {False: [], True: []}
        # Compared even when it is off in the app, so the table shows when it starts to pay.
        self.model = rag.load_reranker(get_settings().reranker_model or rag.RERANKER)

    def hybrid(self, query: str, alpha: float) -> list[rag.Chunk]:
        if (query, alpha) not in self.found:
            start = time.perf_counter()
            self.found[query, alpha] = rag.hybrid(query, max(*CHUNKS, rag.CANDIDATES), alpha)
            self.seconds[False].append(time.perf_counter() - start)
        return self.found[query, alpha]

    def reranked(self, query: str, chunks: list[rag.Chunk]) -> list[rag.Chunk]:
        new = [c for c in chunks if (query, c) not in self.scores]
        if new:
            start = time.perf_counter()
            scores = self.model.rerank(query, [c.embedded_text for c in new])
            self.scores.update(zip(((query, c) for c in new), scores, strict=True))
            if len(new) == len(chunks):  # a whole search, not a top-up of an earlier one
                self.seconds[True].append(time.perf_counter() - start)
        return sorted(chunks, key=lambda c: self.scores[query, c], reverse=True)

    def runbooks(self, query: str, setting: Setting) -> list[str]:
        alpha, chunks, rerank = setting
        found = self.hybrid(query, alpha)
        if rerank:
            found = self.reranked(query, found[: max(chunks, rag.CANDIDATES)])
        return rag.vote(found[:chunks])


def grid() -> list[Setting]:
    return [(a, c, r) for r in (False, True) for a in ALPHAS for c in CHUNKS]


def rank(searches: Searches, split: str) -> list[tuple[Setting, dict[str, Any]]]:
    """Best first: most right runbooks among the three the model reads, then the best order."""

    def scores(setting: Setting) -> dict[str, Any]:
        return score_runbooks(lambda query: searches.runbooks(query, setting), split)

    scored = [(setting, scores(setting)) for setting in grid()]
    return sorted(
        scored, key=lambda x: (x[1]["runbook_recall@3"], x[1]["runbook_mrr"]), reverse=True
    )


def row(name: str, setting: Setting, dev: dict[str, Any], holdout: dict[str, Any]) -> str:
    alpha, chunks, rerank = setting
    cells = [name, f"{alpha:g}", str(chunks), "on" if rerank else "off"]
    cells += [f"{m[k]:.3f}" for m in (dev, holdout) for k in ("runbook_recall@3", "runbook_mrr")]
    return "| " + " | ".join(cells) + " |"


def report() -> str:
    searches = Searches()
    ranked = rank(searches, "dev")
    dev = dict(ranked)
    current: Setting = (rag.ALPHA, rag.CHUNKS, rag.reranker() is not None)
    before: Setting = (0.5, 12, False)

    def line(name: str, setting: Setting) -> str:
        holdout = score_runbooks(lambda q: searches.runbooks(q, setting), "holdout")
        return row(name, setting, dev[setting], holdout)

    lines = [
        f"Questions: {len(cases('dev'))} dev, {len(cases('holdout'))} held-out.",
        "",
        "| Setting | alpha | chunks | reranker | dev recall@3 | dev MRR | held-out recall@3 | held-out MRR |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
        *(line(f"top {n}", setting) for n, (setting, _) in enumerate(ranked[:5], 1)),
        line("before tuning", before),
    ]
    if current in dev:
        lines.append(line("**in use**", current))
    for rerank, name in ((False, "hybrid search"), (True, "reranker, on top")):
        if searches.seconds[rerank]:
            lines.append(
                f"\nMedian time of one {name}: {median(searches.seconds[rerank]) * 1000:.0f} ms."
            )
    return "\n".join(lines)


if __name__ == "__main__":
    try:
        text = report()
    finally:
        rag.client().close()
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as f:
            f.write(f"## Search tuning\n\n{text}\n")
