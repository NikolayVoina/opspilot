"""What the eval run has spent, read from LiteLLM, and a stop before it spends too much.

The eval gate has its own virtual key (app/llm_keys.py). LiteLLM counts the spend of every call made
with it: answers, agents and the judge. So the number here is the bill, not an estimate. LiteLLM
also refuses calls past the key's budget; this module stops earlier, as soon as the run is
projected to go over, so the report says why instead of failing on a refused call.
"""

import json
import urllib.error
import urllib.request

from app.settings import get_settings


class OverBudget(RuntimeError):
    pass


def cap() -> float:
    return get_settings().eval_budget_usd


def spent() -> float | None:
    """USD spent by the eval key so far; None without a virtual key (a laptop with the master key)."""
    secret = get_settings().litellm_api_key
    if not secret:
        return None
    key = secret.get_secret_value()
    base = get_settings().litellm_base_url.rstrip("/")
    request = urllib.request.Request(
        f"{base}/key/info?key={key}", headers={"Authorization": f"Bearer {key}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            return float(json.load(reply)["info"].get("spend") or 0)
    except (urllib.error.URLError, OSError, KeyError, ValueError):
        return None


class Meter:
    """Spend since the start, and whether the rest of the work still fits under the cap."""

    def __init__(self, limit: float | None = None):
        self.limit = cap() if limit is None else limit
        self.start = spent()
        self.sections: dict[str, float] = {}

    def used(self) -> float | None:
        now = spent()
        return None if now is None or self.start is None else now - self.start

    def check(self, done: int, total: int, what: str) -> None:
        """Raise when the spend so far plus this section's cost per step, times its steps, would
        pass the cap. A few steps first, so one slow or costly step does not stop the run."""
        used = self.used()
        if used is None:
            return
        before = self.sections.setdefault(what, used)
        if done < 5:
            return
        projected = before + (used - before) / done * total
        if projected > self.limit:
            raise OverBudget(
                f"{what}: {used:.3f} USD after {done} of {total} steps, "
                f"projected {projected:.2f} USD, cap {self.limit:.2f} USD"
            )
