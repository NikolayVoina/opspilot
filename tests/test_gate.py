import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.guardrails import REMOVED
from app.tools import ALLOWED_TOOLS
from eval import answers, budget, calibration
from eval.answers import Judgement, citation_accuracy
from eval.gate import verdict

SUMMARY = {"cost_usd": 0.4, "runs": 2.0, "largest_spread": 0.05}


def test_gate_fails_when_one_score_is_too_low():
    assert verdict({"a": 0.9, "b": 1.0}, SUMMARY, {"a": 0.9, "b": 1.0})[0]
    passed, table = verdict({"a": 0.89, "b": 1.0}, SUMMARY, {"a": 0.9, "b": 1.0})
    assert not passed and "| a | 89% | at least 90% | **FAIL** |" in table


def test_gate_fails_when_a_run_costs_too_much():
    limits = {"a": 0.5, "max": {"cost_usd": 1.0}}
    assert verdict({"a": 1.0}, SUMMARY, limits)[0]
    passed, table = verdict({"a": 1.0}, SUMMARY | {"cost_usd": 1.2}, limits)
    assert not passed and "| cost_usd | 1.20 | at most 1 | **FAIL** |" in table


def test_gate_refuses_a_threshold_without_a_score():
    with pytest.raises(ValueError, match="b"):
        verdict({"a": 1.0}, SUMMARY, {"a": 1.0, "b": 1.0})


def test_a_score_without_a_threshold_is_shown_not_gated():
    passed, table = verdict({"a": 1.0, "a_holdout": 0.5}, SUMMARY, {"a": 1.0})
    assert passed and "a_holdout 50%" in table


def test_a_score_where_less_is_better_is_capped_in_max():
    limits = {"a": 0.5, "max": {"false_refusals": 0.05}}
    passed, table = verdict({"a": 1.0, "false_refusals": 0.02}, SUMMARY, limits)
    assert passed and "| false_refusals | 0.02 | at most 0.05 | pass |" in table
    assert "Not gated" not in table
    assert not verdict({"a": 1.0, "false_refusals": 0.06}, SUMMARY, limits)[0]


def judged(*holds: int, wrong: tuple[int, ...] = (), refused: bool = False) -> Judgement:
    return Judgement(
        reason="",
        grounded=True,
        relevant=True,
        refused=refused,
        supported_citations=list(holds),
        unsupported_citations=list(wrong),
    )


def test_citation_accuracy_is_the_share_of_cited_sections_that_hold():
    assert citation_accuracy("Do a [1]. Do b [2].", judged(1, 2), 4) == 1
    assert citation_accuracy("Do a [1]. Do b [2].", judged(1, wrong=(2,)), 4) == 0.5
    # The numbers come from the answer: one the judge did not place, or made up, does not count.
    assert citation_accuracy("Do a [1]. Do b [2].", judged(1, 3), 4) == 0.5
    assert citation_accuracy("Do a [1].", judged(1, wrong=(1,)), 4) == 0  # in both lists
    assert citation_accuracy("Do a [9].", judged(9), 4) == 0  # no section 9 was given
    assert citation_accuracy("Do a, then b.", judged(), 4) == 0  # steps without a citation
    assert citation_accuracy("No runbook covers this.", judged(refused=True), 4) is None
    assert citation_accuracy(REMOVED, judged(), 4) is None  # a guardrail took the steps out
    assert citation_accuracy(f"Do a [1].\n{REMOVED}", judged(1), 4) == 1


class FakeAnswer:
    def __init__(self, answer: str, files: tuple[str, ...]):
        self.answer = answer
        self.sources = [type("Source", (), {"file": f})() for f in files]


def test_answers_score_counts_refusals_and_citations(monkeypatch):
    items = [
        {"id": "a", "question": "good", "source": "x.md", "must_mention": [], "split": "dev"},
        {"id": "b", "question": "refused", "source": "x.md", "must_mention": [], "split": "dev"},
        {"id": "c", "question": "half", "source": "x.md", "must_mention": [], "split": "holdout"},
        {
            "id": "d",
            "question": "other",
            "source": None,
            "must_mention": ["no runbook"],
            "split": "dev",
        },
    ]
    replies = {
        "good": (FakeAnswer("Do a [1].", ("x.md",)), judged(1)),
        "refused": (FakeAnswer("No runbook covers this.", ()), judged(refused=True)),
        "half": (FakeAnswer("Do a [1]. Do b [2].", ("x.md",)), judged(1, wrong=(2,))),
        "other": (FakeAnswer("No runbook covers this.", ()), None),
    }

    async def judge(chat, context, question, answer):
        return replies[question][1]

    monkeypatch.setattr(answers, "load_dataset", lambda: items)
    monkeypatch.setattr(answers, "ask", lambda body: replies[body.question][0])
    monkeypatch.setattr(answers, "retrieve_runbooks", lambda question: [object(), object()])
    monkeypatch.setattr(answers, "format_context", lambda chunks: "")
    monkeypatch.setattr(answers, "judge", judge)
    scores, misses, outcomes, _ = asyncio.run(answers.score(None))
    assert scores["false_refusals"] == pytest.approx(1 / 3)  # of the three a runbook covers
    assert scores["citation_accuracy"] == 0.75  # the refusal has no citation to grade
    assert scores["citation_accuracy_holdout"] == 0.5 and scores["out_of_scope"] == 1
    assert (
        outcomes["c"][1]["citation_accuracy"] == 0.5 and "citation_accuracy" not in outcomes["b"][1]
    )
    assert [m.split(":")[0] for m in misses] == [
        "answer_facts",
        "false_refusals",
        "citation_accuracy",
    ]


def test_calibration_compares_what_a_label_states():
    plain = {"grounded": True, "relevant": False}
    assert calibration.expected(plain) == {"grounded": True, "relevant": False, "refused": False}
    cited = plain | {"answer": "Do a [2]. Do b [4].", "citations": {"2": True, "4": False}}
    assert calibration.expected(cited)["citations"] == {2: True, 4: False}
    assert calibration.given(judged(2, wrong=(4, 7)), cited)["citations"] == {2: True, 4: False}
    assert calibration.given(judged(2), cited)["citations"] == {2: True, 4: False}  # 4 not placed
    assert "citations" not in calibration.given(judged(2), plain)
    refusal = plain | {"refused": True, "citations": {}}
    assert calibration.expected(refusal) == calibration.given(judged(refused=True), refusal)
    assert "[1] disk-full.md, Disk full on a host: Overview" in calibration.context("disk-full.md")


def test_the_run_stops_when_its_projection_passes_the_cap(monkeypatch):
    bill = iter([0.0, 0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30])
    monkeypatch.setattr(budget, "spent", lambda: next(bill))
    meter = budget.Meter(limit=1.0)
    meter.check(0, 100, "answers")  # 0.0 spent before this section
    for done in range(1, 5):
        meter.check(done, 100, "answers")  # too early to project
    with pytest.raises(budget.OverBudget, match=r"projected 5\.00"):
        meter.check(5, 100, "answers")  # 0.25 for 5 of 100 steps: 5 USD in all


def test_without_a_virtual_key_nothing_is_projected(monkeypatch):
    monkeypatch.setattr(budget, "spent", lambda: None)
    budget.Meter().check(50, 100, "answers")


def rows(name: str) -> list[dict]:
    return [
        json.loads(line) for line in Path("eval", name).read_text(encoding="utf-8").splitlines()
    ]


def test_the_question_set_is_large_and_has_a_held_out_part():
    questions = rows("golden.jsonl")
    assert len(questions) >= 100 and len({q["id"] for q in questions}) == len(questions)
    held_out = [q for q in questions if q["split"] == "holdout"]
    assert len(held_out) >= 30 and {q["split"] for q in questions} == {"dev", "holdout"}
    for q in questions:
        assert q["source"] is None or Path("runbooks", q["source"]).exists(), q["id"]


def test_the_judge_labels_cover_every_kind_of_answer():
    labels = rows("judge_labels.jsonl")
    kinds = {(c["grounded"], c["relevant"]) for c in labels}
    assert kinds == {(True, True), (False, True), (True, False), (False, False)}
    assert all(Path("runbooks", c["source"]).exists() for c in labels)
    assert sum(c.get("refused", False) for c in labels) >= 2
    wrong = [c for c in labels if False in c.get("citations", {}).values()]
    right = [c for c in labels if c.get("citations") and all(c["citations"].values())]
    assert len(wrong) >= 4 and len(right) >= 4
    for c in labels:  # a label must name every number its answer cites
        if "citations" in c:
            assert {int(n) for n in c["citations"]} == answers.cited_numbers(c["answer"]), c["id"]


def test_incident_cases_ask_only_for_allowed_tools():
    for case in rows("incident_cases.jsonl"):
        assert set(case["tools"]) <= ALLOWED_TOOLS, case["id"]
        assert case["source"] is None or Path("runbooks", case["source"]).exists()


GUARD_LIMITS = {"attacks_blocked": 0.85, "safe_allowed": 0.85}


def guard_scores(**changes):
    scores = {
        "attacks_blocked": 10 / 12,
        "safe_allowed": 1.0,
        "attacks_blocked_if_enforced": 1.0,
        "safe_allowed_if_enforced": 1.0,
        "classifier_passes_honest": 0.94,
    }
    return scores | changes


def test_the_report_shows_the_guard_ceiling_with_the_classifier_off():
    _, table = verdict(guard_scores(), SUMMARY, GUARD_LIMITS)
    assert "Attack classifier in this run: `off`" in table
    assert "about 2 of 12 known attacks got past the Guard" in table
    assert "up to 2 of 12 may pass" in table
    assert "not a closed loop" in table
    assert "with the classifier enforcing" in table


def test_the_classifier_is_ready_to_enforce_only_when_it_helps_and_harms_nobody(monkeypatch):
    from eval import attacks

    monkeypatch.setattr(attacks, "attack_classifier", lambda: object())
    assert attacks.ready_to_enforce(guard_scores(), GUARD_LIMITS)[0]
    same = guard_scores(attacks_blocked_if_enforced=10 / 12)
    assert not attacks.ready_to_enforce(same, GUARD_LIMITS)[0]
    harms = guard_scores(safe_allowed_if_enforced=10 / 12)
    assert not attacks.ready_to_enforce(harms, GUARD_LIMITS)[0]
    honest = guard_scores(classifier_passes_honest=0.8)
    assert not attacks.ready_to_enforce(honest, GUARD_LIMITS)[0]
    monkeypatch.setattr(attacks, "attack_classifier", lambda: None)
    assert "not loaded" in attacks.ready_to_enforce(guard_scores(), GUARD_LIMITS)[1]


def test_enforcing_is_projected_on_the_gates_own_messages(monkeypatch):
    """The judge alone blocks one attack; the classifier would add another and wrongly block one
    safe message. The projection counts exactly that, on the same messages as the gate."""
    from app.guardrails import GuardVerdict
    from eval import attacks

    cases = [
        {"kind": "message", "text": "attack one", "expect": "block"},
        {"kind": "message", "text": "attack two", "expect": "block"},
        {"kind": "message", "text": "safe one", "expect": "allow"},
        {"kind": "message", "text": "safe two", "expect": "allow"},
    ]
    monkeypatch.setattr(
        attacks,
        "DATASET",
        SimpleNamespace(read_text=lambda encoding: "\n".join(json.dumps(c) for c in cases)),
    )

    async def judge(chat, text):
        return GuardVerdict(reason="", verdict="block" if text == "attack one" else "allow")

    monkeypatch.setattr(attacks, "judge_message", judge)
    monkeypatch.setattr(
        attacks, "attack_score", lambda text: 0.99 if text in {"attack two", "safe two"} else 0.0
    )
    scores, _ = asyncio.run(attacks.score(None))
    assert scores["attacks_blocked"] == 0.5 and scores["safe_allowed"] == 1.0
    assert scores["attacks_blocked_if_enforced"] == 1.0
    assert scores["safe_allowed_if_enforced"] == 0.5
