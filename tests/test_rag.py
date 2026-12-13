import math
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import main, rag
from app.guardrails import GuardVerdict
from eval.retrieval import (
    average_precision,
    cases,
    context_scores,
    load_dataset,
    ndcg_at,
    recall_at,
    reciprocal_rank,
    score,
    score_incidents,
    score_runbooks,
)

DOC = """# Disk full
Intro.
## Diagnose
```bash
## not a heading
df -h
```
## Fix
Clean up.
"""


def test_split_keeps_sections_and_code_comments_together():
    chunks = list(rag.split_markdown("disk.md", DOC))
    assert [c.section for c in chunks] == ["Overview", "Diagnose", "Fix"]
    assert {c.title for c in chunks} == {"Disk full"}
    assert "## not a heading" in chunks[1].text


def test_dataset_points_at_existing_runbooks():
    files = {c.source for c in rag.load_chunks()}
    items = load_dataset()
    assert len(items) >= 100
    assert len({i["id"] for i in items}) == len(items)
    assert {i["source"] for i in items if i["source"]} == files


def test_ask_returns_only_cited_sources(monkeypatch):
    chunks = list(rag.split_markdown("disk.md", DOC))
    monkeypatch.setattr(main, "retrieve_runbooks", lambda q: chunks)
    sent = {}

    def create(**kwargs):
        sent.update(kwargs)
        message = SimpleNamespace(content="Clean up [3]. Also [9].")
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(main, "llm", lambda: fake)
    monkeypatch.setattr(main, "guard_question", lambda q: GuardVerdict(reason="", verdict="allow"))

    body = TestClient(main.app).post("/v1/ask", json={"question": "disk?"}).json()
    assert body["sources"] == [{"number": 3, "file": "disk.md", "section": "Fix"}]
    assert "Clean up." in sent["messages"][0]["content"]


def chunk(source: str, text: str = "x") -> rag.Chunk:
    return rag.Chunk(source, "Title", text, text)


def test_reranker_reorders_a_wide_search_and_keeps_the_best(monkeypatch):
    found = [chunk("a.md", "disk"), chunk("b.md", "memory leak"), chunk("c.md", "memory")]
    asked = {}

    class Model:
        def rerank(self, question, texts):
            return [text.count("memory") + text.count("leak") for text in texts]

    def hybrid(question, limit, alpha=rag.ALPHA):
        asked["limit"] = limit
        return found

    monkeypatch.setattr(rag, "hybrid", hybrid)
    monkeypatch.setattr(rag, "reranker", lambda: Model())
    assert [c.source for c in rag.retrieve("memory leak", k=2)] == ["b.md", "c.md"]
    assert asked["limit"] == rag.CANDIDATES  # wider than k, so the reranker has a choice

    monkeypatch.setattr(rag, "reranker", lambda: None)
    assert [c.source for c in rag.retrieve("memory leak", k=2)] == ["a.md", "b.md"]
    assert asked["limit"] == 2


def test_several_fair_matches_outvote_one_lucky_match():
    ranked = [chunk("lucky.md"), chunk("fair.md"), chunk("fair.md"), chunk("fair.md")]
    assert rag.vote(ranked) == ["fair.md", "lucky.md"]


def test_search_metrics():
    ranked = ["a", "b", "c", "d"]
    assert reciprocal_rank({"c"}, ranked) == pytest.approx(1 / 3)
    assert reciprocal_rank({"z"}, ranked) == 0
    assert recall_at(2, {"a", "c"}, ranked) == 0.5
    assert recall_at(3, {"a", "c"}, ranked) == 1
    perfect = score_runbooks(lambda query: ["x.md"], "holdout")
    assert perfect["runbook_mrr"] < 1  # no runbook is called x.md
    assert {len(relevant) > 1 for _, _, relevant in cases("dev")} == {True, False}
    assert all(len(relevant) == 1 for _, _, relevant in cases("holdout"))


def test_ndcg_rewards_the_whole_order_not_only_the_first_place():
    assert ndcg_at(10, {"a"}, ["a", "b", "c"]) == 1
    assert ndcg_at(10, {"b"}, ["a", "b", "c"]) == pytest.approx(1 / math.log2(3))
    assert ndcg_at(10, {"z"}, ["a", "b", "c"]) == 0
    # Two right runbooks: MRR is 1 for both orders, nDCG tells them apart.
    both_first, one_last = ["a", "b", "c"], ["a", "c", "b"]
    assert reciprocal_rank({"a", "b"}, both_first) == reciprocal_rank({"a", "b"}, one_last) == 1
    assert ndcg_at(10, {"a", "b"}, both_first) == 1
    assert ndcg_at(10, {"a", "b"}, one_last) == pytest.approx(1.5 / (1 + 1 / math.log2(3)))
    assert ndcg_at(1, {"a", "b"}, ["c", "a"]) == 0  # nothing right in the first k


def test_context_precision_is_average_precision_and_the_plain_share():
    assert average_precision([True, True, False, False]) == 1  # the right ones come first
    assert average_precision([False, True]) == 0.5
    assert average_precision([True, False, True]) == pytest.approx((1 + 2 / 3) / 2)
    assert average_precision([False, False]) == 0
    context = [chunk("right.md"), chunk("right.md"), chunk("noise.md"), chunk("noise.md")]
    assert context_scores({"right.md"}, context) == (1, 0.5)
    assert context_scores({"right.md"}, context[::-1]) == (pytest.approx((1 / 3 + 2 / 4) / 2), 0.5)
    assert context_scores({"right.md"}, []) == (0, 0)


def test_grid_search_reports_every_setting_on_dev_and_held_out(monkeypatch):
    from eval import tune

    everything = rag.load_chunks()

    class Model:
        def rerank(self, question, texts):
            words = set(question.lower().split())
            return [len(words & set(text.lower().split())) for text in texts]

    monkeypatch.setattr(rag, "hybrid", lambda question, limit, alpha=0.5: everything[:limit])
    monkeypatch.setattr(rag, "load_reranker", lambda name: Model())
    assert len(tune.grid()) == 40
    table = tune.report()
    assert "| top 1 |" in table and "| before tuning | 0.5 | 12 | off |" in table
    assert "| **in use** | 0.5 | 12 | off |" in table
    assert "70 dev, 35 held-out" in table


@pytest.mark.integration
def test_reindex_switches_the_alias_and_can_be_rolled_back():
    chunks = rag.load_chunks()
    db = rag.client()
    rag.ingest(chunks[:5])
    first = db.alias.get(alias_name=rag.ALIAS).collection
    assert rag.ingest(chunks) == len(chunks)
    second = db.alias.get(alias_name=rag.ALIAS).collection
    assert second > first and rag.collections(db)[-2:] == [first, second]
    assert len(db.collections.use(rag.ALIAS)) == len(chunks)

    with pytest.raises(RuntimeError):  # two chunks with one id: the new index is incomplete
        rag.ingest([chunks[0], chunks[0]])
    assert db.alias.get(alias_name=rag.ALIAS).collection == second  # search never saw it

    assert rag.rollback() == first
    assert len(db.collections.use(rag.ALIAS)) == 5
    rag.ingest(chunks)
    assert len(rag.collections(db)) == 2  # the live one and one to go back to


@pytest.mark.integration
def test_retrieval_quality_and_repeatable_ingest():
    chunks = rag.load_chunks()
    assert rag.ingest(chunks) == len(chunks)
    assert rag.ingest(chunks) == len(chunks)
    result = score()
    print(result)
    assert result["hit@4"] >= 0.9
    assert result["mrr"] >= 0.9
    assert result["runbook_recall@3"] >= 0.95
    incidents = score_incidents()
    print(incidents)
    assert incidents["section_recall"] >= 0.9
