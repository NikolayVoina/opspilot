"""python -m eval.push_dataset: upload the golden questions to Langfuse (safe to rerun)."""

from langfuse import get_client

from eval.retrieval import load_dataset

NAME = "opspilot-golden"


def item_id(key: str) -> str:
    return f"{NAME}-{key}"


def push() -> int:
    langfuse = get_client()
    langfuse.create_dataset(name=NAME)
    items = load_dataset()
    for item in items:
        langfuse.create_dataset_item(
            dataset_name=NAME,
            id=item_id(item["id"]),
            input={"question": item["question"]},
            expected_output={"source": item["source"], "must_mention": item["must_mention"]},
            metadata={"split": item.get("split", "dev")},
        )
    return len(items)


if __name__ == "__main__":
    print(f"uploaded {push()} items to {NAME}")
