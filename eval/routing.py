"""python -m eval.routing: does the router send each message to the right agents?"""

import asyncio
import json
from pathlib import Path
from typing import Any

from app.graph import Chat, decide_route
from app.main import make_chat

DATASET = Path(__file__).parent / "routing.jsonl"
MIN_ACCURACY = 0.9


async def score(chat: Chat) -> dict[str, Any]:
    cases = [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines()]
    decisions = [await decide_route(chat, c["message"]) for c in cases]
    misses = [
        {**c, "got": d.route, "reason": d.reason}
        for c, d in zip(cases, decisions, strict=True)
        if d.route != c["route"]
    ]
    accuracy = round(1 - len(misses) / len(cases), 3)
    return {"cases": len(cases), "accuracy": accuracy, "misses": misses}


if __name__ == "__main__":
    result = asyncio.run(score(make_chat()))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    raise SystemExit(result["accuracy"] < MIN_ACCURACY)
