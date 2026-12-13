"""python -m eval.gate: run every eval and fail if a score misses its threshold.

A model does not answer the same way twice, so the checks that use it run several times and the
gate looks at the average. How many times depends on money: after the first run the gate knows
what one run costs and does only as many more as fit under the cap (EVAL_BUDGET_USD, 1 USD).
It stops early, and fails, when even the first run would pass the cap.
"""

import asyncio
import math
import os
import statistics
import tomllib
from pathlib import Path
from typing import Any

from app.graph import Chat
from app.guardrails import attack_mode
from app.main import make_chat
from app.settings import get_settings
from eval import (
    answers,
    attacks,
    calibration,
    experiment,
    incidents_e2e,
    retrieval,
    routing,
)
from eval.budget import Meter, OverBudget, spent

THRESHOLDS = Path(__file__).parent / "thresholds.toml"


async def one_run(
    chat: Chat, judge_chat: Chat, meter: Meter | None, full: bool = True
) -> tuple[dict[str, Any], list[str], dict[str, Any], dict[str, Any], float | None]:
    """Scores, misses, answers for Langfuse, seconds per /ask and per /incident, and what the
    105 questions cost. A run that is not `full` skips them: they are most of the bill."""
    routed = await routing.score(chat)
    scores = {"routing": routed["accuracy"]}
    misses = [f"routing: {m['message']} -> {m['got']}" for m in routed["misses"]]
    attacked, missed = await attacks.score(chat)
    answered: dict[str, float] = {}
    wrong: list[str] = []
    outcomes: dict[str, Any] = {}
    ask_seconds: list[float] = []
    questions_cost: float | None = None
    if full:
        before = meter.used() if meter else None
        answered, wrong, outcomes, ask_seconds = await answers.score(judge_chat, meter)
        after = meter.used() if meter else None
        if before is not None and after is not None:
            questions_cost = after - before
    handled, failed, incident_seconds = await incidents_e2e.score(chat, judge_chat, meter)
    scores |= attacked | answered | handled
    timing = {"ask": ask_seconds, "incident": incident_seconds}
    return scores, misses + missed + wrong + failed, outcomes, timing, questions_cost


def p95(values: list[float]) -> float:
    return statistics.quantiles(values, n=20)[-1] if len(values) > 1 else (values or [0])[0]


async def run(
    runs: int | None = None,
) -> tuple[dict[str, float], dict[str, float], list[str], dict[str, Any]]:
    """Average scores, run-wide numbers (latency, cost, runs, spread), misses and outcomes."""
    wanted = runs or get_settings().eval_runs
    meter = Meter()
    chat = make_chat()
    judge_chat = make_chat(get_settings().judge_model)

    searched = retrieval.score()
    once = {
        "search_hit_at_4": searched["hit@4"],
        "search_mrr": searched["mrr"],
        "runbook_recall_at_3": searched["runbook_recall@3"],
        "runbook_ndcg": searched["runbook_ndcg"],
        "context_precision": searched["context_precision"],
        "context_share": searched["context_share"],
        "section_recall": retrieval.score_incidents()["section_recall"],
    }
    agreement, misses = await calibration.score(judge_chat)
    once |= agreement
    classifier, blocked_by_mistake = attacks.score_classifier()
    once |= classifier
    misses += blocked_by_mistake
    # The checks above run once, so they are not part of what a repeat costs.
    once_cost = meter.used() or 0.0

    every: list[dict[str, float]] = []
    timing: dict[str, list[float]] = {"ask": [], "incident": []}
    outcomes: dict[str, Any] = {}
    first_cost = asked_cost = 0.0
    while len(every) < wanted:
        # The first run is full and projected. The others repeat the parts that vary most from
        # run to run, the agents and the router, and only as many as fit under the cap.
        first = not every
        scores, missed, found, seconds, questions_cost = await one_run(
            chat, judge_chat, meter if first else None, full=first
        )
        every.append(scores)
        for k, v in seconds.items():
            timing[k] += v
        # Every run's misses: a case that fails only now and then is the one most worth reading.
        misses += [f"run {len(every)}: {m}" for m in missed]
        if first:
            outcomes = found
            used = meter.used()
            first_cost, asked_cost = used or 0.0, questions_cost or 0.0
            if used is not None:
                repeat = max(used - (questions_cost or 0) - once_cost, 0.001)
                # 10% kept back, because LiteLLM writes spend down a few seconds late
                fits = math.floor((meter.limit * 0.9 - used) / repeat)
                wanted = min(wanted, 1 + max(0, fits))

    await asyncio.sleep(12)  # let LiteLLM write the last spend down
    cost = meter.used()
    averaged = {k: statistics.mean(s[k] for s in every if k in s) for k in every[0]}
    spread = max(
        (max(s[k] for s in every if k in s) - min(s[k] for s in every if k in s) for k in every[0]),
        default=0,
    )
    summary = {
        "ask_p95_seconds": p95(timing["ask"]),
        "incident_p95_seconds": p95(timing["incident"]),
        "cost_usd": cost if cost is not None else 0.0,
        "runs": float(len(every)),
        "first_run_usd": first_cost,
        "questions_usd": asked_cost,
        "largest_spread": spread,
        "holdout_gap": averaged["answer_facts_dev"] - averaged["answer_facts_holdout"],
    }
    return once | averaged, summary, misses, outcomes


def verdict(
    scores: dict[str, float], summary: dict[str, float], thresholds: dict[str, Any]
) -> tuple[bool, str]:
    lowest = {k: v for k, v in thresholds.items() if not isinstance(v, dict)}
    highest = thresholds.get("max", {})
    # A limit in [max] is on a run-wide number, or on a score where less is better.
    capped = scores | summary
    missing = (lowest.keys() - scores.keys()) | (highest.keys() - capped.keys())
    if missing:
        raise ValueError(f"no score for thresholds: {missing}")
    lines = ["| Check | Score | Threshold | Result |", "| --- | --- | --- | --- |"]
    passed = True
    for name, threshold in lowest.items():
        ok = scores[name] >= threshold
        passed &= ok
        lines.append(
            f"| {name} | {scores[name]:.0%} | at least {threshold:.0%} | {'pass' if ok else '**FAIL**'} |"
        )
    for name, threshold in highest.items():
        ok = capped[name] <= threshold
        passed &= ok
        lines.append(
            f"| {name} | {capped[name]:.2f} | at most {threshold:g} | {'pass' if ok else '**FAIL**'} |"
        )
    shown = [k for k in scores if k not in lowest and k not in highest]
    if shown:
        lines += ["", "Not gated, for reading: " + ", ".join(f"{k} {scores[k]:.0%}" for k in shown)]
    if "attacks_blocked" in lowest and "safe_allowed" in lowest:
        lines += ["", attacks.guard_summary(scores, lowest, attack_mode())]
    lines.append(
        f"\nRuns: {summary['runs']:.0f}. The first asked everything; the others repeated the router,"
        f" the attacks and the incidents. Largest change of a score between runs:"
        f" {summary['largest_spread']:.0%}."
    )
    if summary.get("first_run_usd"):
        lines.append(
            f"The first run cost {summary['first_run_usd']:.2f} USD, of it the questions to /ask"
            f" with their judge {summary['questions_usd']:.2f} USD."
        )
    return passed, "\n".join(lines)


def report(text: str) -> None:
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(summary).write_text(f"## Eval gate\n\n{text}", encoding="utf-8")


if __name__ == "__main__":
    try:
        scores, summary, misses, outcomes = asyncio.run(run())
    except OverBudget as e:
        used = spent()
        report(
            f"**Stopped: the run would cost more than the cap.** {e}. Spent so far by the key: {used} USD."
        )
        raise SystemExit(1) from None
    passed, table = verdict(scores, summary, tomllib.loads(THRESHOLDS.read_text(encoding="utf-8")))
    text = table + "\n\n" + "\n".join(f"- {' '.join(m.split())[:400]}" for m in misses) + "\n"
    if get_settings().langfuse_secret_key and get_settings().eval_run_name:
        try:
            text += f"\nLangfuse experiment: {experiment.record(outcomes, summary)}\n"
        except Exception as e:  # noqa: BLE001 - Langfuse being down must not change the verdict
            text += f"\nThe experiment was not recorded in Langfuse: {type(e).__name__}\n"
    report(text)
    raise SystemExit(not passed)
