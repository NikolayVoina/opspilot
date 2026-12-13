"""python -m eval.compare: the API model against our own, on the same questions.

For each model: how often the answer has the key facts and the right source, how often the judge
finds nothing invented, how fast it answers, and what 1,000 answers cost. An API model is paid per
token; our own model is paid per hour of its server, so its price per answer depends on how many
answers the server gives in an hour.

    COMPARE_MODELS=fast,selfhosted COMPARE_QUESTIONS=20 SELFHOSTED_USD_PER_HOUR=0 python -m eval.compare
"""

import asyncio
import os
import statistics
import time
from pathlib import Path
from typing import Any

from app.citations import format_context
from app.graph import Chat
from app.main import Ask, make_chat
from app.main import answer as ask
from app.rag import retrieve_runbooks
from app.settings import get_settings
from eval.answers import judge
from eval.budget import Meter
from eval.retrieval import load_dataset


def questions(count: int) -> list[dict[str, Any]]:
    """Dev questions that have a runbook, spread over all runbooks."""
    covered = [i for i in load_dataset() if i["source"] and i.get("split", "dev") == "dev"]
    step = max(1, len(covered) // count)
    return covered[::step][:count]


async def one_model(
    model: str, items: list[dict[str, Any]], judge_chat: Chat, meter: Meter
) -> dict[str, Any]:
    os.environ["LLM_MODEL"] = model  # read by /ask on every call
    get_settings.cache_clear()
    spent_before = meter.used() or 0.0
    facts, grounded, seconds = [], [], []
    for item in items:
        started = time.perf_counter()
        answer = await asyncio.to_thread(ask, Ask(question=item["question"]))
        seconds.append(time.perf_counter() - started)
        said = all(w.lower() in answer.answer.lower() for w in item["must_mention"])
        facts.append(said and item["source"] in {s.file for s in answer.sources})
        chunks = await asyncio.to_thread(retrieve_runbooks, item["question"])
        verdict = await judge(judge_chat, format_context(chunks), item["question"], answer.answer)
        grounded.append(verdict.grounded)
    await asyncio.sleep(12)  # LiteLLM writes spend down a few seconds late
    spent = (meter.used() or 0.0) - spent_before
    return {"facts": facts, "grounded": grounded, "seconds": seconds, "spent": spent}


def per_thousand(model: str, result: dict[str, Any]) -> float:
    """USD for 1,000 answers. Per token for API models; per hour of the server for our own."""
    if model == "selfhosted":
        hourly = get_settings().selfhosted_usd_per_hour
        answers_per_hour = 3600 / statistics.mean(result["seconds"])
        return float(hourly / answers_per_hour * 1000)
    return float(result["spent"] / len(result["seconds"]) * 1000)


def table(results: dict[str, dict[str, Any]]) -> str:
    lines = [
        "| Model | Facts and source | Nothing invented | Median s | p95 s | USD per 1,000 answers |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for model, r in results.items():
        p95 = (
            statistics.quantiles(r["seconds"], n=20)[-1]
            if len(r["seconds"]) > 1
            else r["seconds"][0]
        )
        lines.append(
            f"| {model} | {statistics.mean(r['facts']):.0%} | {statistics.mean(r['grounded']):.0%} "
            f"| {statistics.median(r['seconds']):.1f} | {p95:.1f} "
            f"| {per_thousand(model, r):.2f} |"
        )
    return "\n".join(lines)


async def main() -> str:
    models = get_settings().compare_models.split(",")
    items = questions(get_settings().compare_questions)
    meter = Meter()
    # The judge is billed to another key, so the eval key's spend is the answers alone.
    answers_key = os.environ.pop("LITELLM_API_KEY", None)
    get_settings.cache_clear()
    judge_chat = make_chat(get_settings().judge_model)
    if answers_key:
        os.environ["LITELLM_API_KEY"] = answers_key
    get_settings.cache_clear()
    results = {m: await one_model(m, items, judge_chat, meter) for m in models}
    hourly = f"{get_settings().selfhosted_usd_per_hour:g}"
    return (
        f"{table(results)}\n\n{len(items)} questions, one at a time. Our own model is "
        f"priced at {hourly} USD per hour of its server; the judge is not in any price.\n"
    )


if __name__ == "__main__":
    text = asyncio.run(main())
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(summary).write_text(f"## API model or our own\n\n{text}", encoding="utf-8")
