"""python -m eval.calibration: does the judge agree with people?

eval/judge_labels.jsonl holds answers labelled by hand against their runbook: good ones, ones with
an invented step, ones beside the question, refusals, and ones whose citation points at a section
that does not say it. A judge that disagrees with these labels cannot be trusted to grade the real
answers, so the gate checks this first.

A label without `refused` means the answer is not a refusal. For a refusal only that one field
is compared: whether "no runbook covers this" is grounded or on topic is a matter of taste, and
the gate does not need it. `citations` maps each cited section
number to whether that section supports what is said next to it; a label without it leaves the
judge's opinion of the citations unchecked.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

from app.citations import format_context
from app.graph import Chat
from app.main import make_chat
from app.rag import split_markdown
from app.settings import get_settings
from eval.answers import Judgement, cited_numbers, judge

HERE = Path(__file__).parent
LABELS = HERE / "judge_labels.jsonl"
RUNBOOKS = HERE.parent / "runbooks"


def load() -> list[dict[str, Any]]:
    return [json.loads(line) for line in LABELS.read_text(encoding="utf-8").splitlines()]


def context(source: str) -> str:
    """The runbook as the answering model sees it: numbered sections."""
    text = (RUNBOOKS / source).read_text(encoding="utf-8")
    return format_context(list(split_markdown(source, text)))


def expected(case: dict[str, Any]) -> dict[str, object]:
    if case.get("refused"):
        return {"refused": True}
    wanted: dict[str, object] = {k: case[k] for k in ("grounded", "relevant")} | {"refused": False}
    if "citations" in case:
        wanted["citations"] = {int(n): ok for n, ok in case["citations"].items()}
    return wanted


def given(verdict: Judgement, case: dict[str, Any]) -> dict[str, object]:
    if case.get("refused"):
        return {"refused": verdict.refused}
    got: dict[str, object] = {
        "grounded": verdict.grounded,
        "relevant": verdict.relevant,
        "refused": verdict.refused,
    }
    if "citations" in case:
        # Read the way the score reads it: a cited number holds only if the judge says so.
        holds = set(verdict.supported_citations) - set(verdict.unsupported_citations)
        got["citations"] = {n: n in holds for n in cited_numbers(case["answer"])}
    return got


async def score(judge_chat: Chat) -> tuple[dict[str, float], list[str]]:
    """Agreement on everything a label states, and the same for the citation labels alone."""
    agree: list[bool] = []
    citations: list[bool] = []
    misses = []
    for case in load():
        verdict = await judge(judge_chat, context(case["source"]), case["question"], case["answer"])
        wanted, got = expected(case), given(verdict, case)
        agree.append(got == wanted)
        if "citations" in wanted:
            citations.append(got["citations"] == wanted["citations"])
        if got != wanted:
            misses.append(
                f"judge_agreement: {case['id']} expected {wanted}, got {got}: {verdict.reason}"
            )
    return {
        "judge_agreement": sum(agree) / len(agree),
        "judge_agreement_citations": sum(citations) / len(citations),
    }, misses


if __name__ == "__main__":
    scores, misses = asyncio.run(score(make_chat(get_settings().judge_model)))
    print(json.dumps(scores), *misses, sep="\n")
