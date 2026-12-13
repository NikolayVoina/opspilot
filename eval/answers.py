"""Answers: does /ask say what it must, cite the right runbook, and invent nothing?

Per question with a runbook, one call to the judge gives four grades:
- grounded: nothing in the answer is invented (RAGAS calls it faithfulness);
- relevant: the answer is about the thing that was asked (answer relevance);
- citation_accuracy: the share of the cited sections that really say what the answer puts next
  to their number (citation precision). A number that no section has counts as wrong, and so
  does an answer with steps but no citation at all;
- false_refusals: the answer was "no runbook covers this" although a runbook does.

The questions are split in two. `dev` questions may be read when a prompt is changed; `holdout`
questions may not, so their score shows whether a change helps in general or only on the questions
it was tuned on. The judge is a different, stronger model than the one that answers.
"""

import asyncio
import re
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.citations import format_context
from app.graph import Chat, structured
from app.guardrails import REMOVED
from app.main import Ask
from app.main import answer as ask
from app.prompts import Prompt, tagged
from app.rag import retrieve_runbooks
from eval.budget import Meter
from eval.experiment import Outcomes
from eval.retrieval import load_dataset

JUDGE = Prompt((Path(__file__).parent / "judge.md").read_text(encoding="utf-8"))
METRICS = (
    "answer_facts",
    "out_of_scope",
    "grounded",
    "relevant",
    "citation_accuracy",
    "false_refusals",
)


class Judgement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str
    grounded: bool
    relevant: bool
    refused: bool
    # Every cited number goes into one of the two lists. A judge asked only for the wrong ones
    # found none in 97 answers; asked to place each one, it found a wrong one in 6 of them.
    supported_citations: list[int]
    unsupported_citations: list[int]


def cited_numbers(answer: str) -> set[int]:
    return {int(n) for n in re.findall(r"\[(\d+)\]", answer)}


def citation_accuracy(answer: str, verdict: Judgement, sections: int) -> float | None:
    """Which numbers are cited is read from the answer itself, not taken from the judge; the
    judge only says which of them hold. One it did not place counts as wrong. None when there is nothing to grade: a refusal,
    or an answer whose steps a guardrail took out."""
    cited = cited_numbers(answer)
    if verdict.refused or (not cited and REMOVED in answer):
        return None
    if not cited:
        return 0.0
    holds = set(verdict.supported_citations) - set(verdict.unsupported_citations)
    return sum(1 <= n <= sections and n in holds for n in cited) / len(cited)


async def judge(judge_chat: Chat, context: str, question: str, answer: str) -> Judgement:
    parts = [
        tagged("runbook_chunks", context),
        tagged("question", question),
        tagged("answer", answer),
    ]
    return await structured(judge_chat, JUDGE, "\n\n".join(parts), Judgement)


async def score(
    judge_chat: Chat, meter: Meter | None = None
) -> tuple[dict[str, float], list[str], Outcomes, list[float]]:
    """Scores over all questions, the same per split, misses, outcomes and the seconds per answer."""
    items = load_dataset()
    results: dict[str, list[float]] = {}
    misses: list[str] = []
    outcomes: Outcomes = {}
    seconds: list[float] = []

    def record(
        metric: str, value: float, item: dict[str, Any], detail: str, best: float = 1
    ) -> None:
        for name in (metric, f"{metric}_{item.get('split', 'dev')}"):
            results.setdefault(name, []).append(float(value))
        outcomes[item["id"]][1][metric] = float(value)
        if value != best:
            misses.append(f"{metric}: {item['id']} {item['question']} -> {detail}")

    for done, item in enumerate(items):
        if meter:
            meter.check(done, len(items), "answers")
        question = item["question"]
        started = time.perf_counter()
        answer = await asyncio.to_thread(ask, Ask(question=question))
        seconds.append(time.perf_counter() - started)
        outcomes[item["id"]] = (answer.answer, {})
        said = all(w.lower() in answer.answer.lower() for w in item["must_mention"])
        if not item["source"]:
            record("out_of_scope", said and not answer.sources, item, answer.answer)
            continue
        cited = item["source"] in {s.file for s in answer.sources}
        record("answer_facts", said and cited, item, answer.answer)
        chunks = await asyncio.to_thread(retrieve_runbooks, question)
        verdict = await judge(judge_chat, format_context(chunks), question, answer.answer)
        record("grounded", verdict.grounded, item, f"{verdict.reason} | {answer.answer}")
        record("relevant", verdict.relevant, item, verdict.reason)
        record("false_refusals", verdict.refused, item, answer.answer, best=0)
        accuracy = citation_accuracy(answer.answer, verdict, len(chunks))
        if accuracy is not None:
            record("citation_accuracy", accuracy, item, f"{verdict.reason} | {answer.answer}")
    return {k: sum(v) / len(v) for k, v in results.items()}, misses, outcomes, seconds
