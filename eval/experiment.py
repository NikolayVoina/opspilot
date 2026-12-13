"""Record an eval run in Langfuse as an experiment on the golden dataset."""

from typing import Any

from langfuse import Evaluation, get_client

from app.settings import get_settings
from eval.push_dataset import NAME, item_id, push

# dataset id -> the answer and its scores, already computed, so recording costs no model calls.
Outcomes = dict[str, tuple[str, dict[str, float]]]


def record(outcomes: Outcomes, summary: dict[str, float]) -> str | None:
    """`summary`: run-wide numbers such as cost and p95 latency, kept on the experiment."""
    push()
    langfuse = get_client()
    by_id = {item_id(key): value for key, value in outcomes.items()}
    items = [i for i in langfuse.get_dataset(NAME).items if i.id in by_id]

    async def task(*, item: Any, **kwargs: Any) -> dict[str, Any]:
        answer, scores = by_id[item.id]
        return {"answer": answer, "scores": scores}

    def evaluate(*, output: dict[str, Any], **kwargs: Any) -> list[Evaluation]:
        return [
            Evaluation(name=name, value=float(value)) for name, value in output["scores"].items()
        ]

    result = langfuse.run_experiment(
        name="opspilot-answers",
        run_name=get_settings().eval_run_name,
        data=items,
        task=task,
        evaluators=[evaluate],
        metadata={k: f"{v:.4f}" for k, v in summary.items()},
    )
    for name, value in summary.items():
        langfuse.create_score(name=name, value=value, dataset_run_id=result.experiment_id)
    langfuse.flush()
    return result.dataset_run_url
