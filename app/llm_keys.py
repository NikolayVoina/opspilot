"""Creates or updates the virtual keys of the LiteLLM gateway.

    python -m app.llm_keys app eval

Programs never get the master key. Each gets its own virtual key, which LiteLLM limits by model,
money and requests per minute. The key values come from the environment (LITELLM_KEY_APP,
LITELLM_KEY_EVAL), so the caller decides where they are kept. Running it again changes nothing
but the limits.

Only the standard library, so it runs in any image that has Python.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from app.settings import get_settings

KEYS = {
    # The api: the agents' model and its fallbacks, and the judge of live reports. At most 5 USD a day.
    "app": {
        "models": ["fast", "fast-bedrock", "fast-backup", "selfhosted", "judge"],
        "max_budget": 5.0,
        "budget_duration": "1d",
        "rpm_limit": 60,
        "tpm_limit": 200_000,
    },
    # The eval gate: any model, because the judge uses a stronger one. 1 USD a run: CI starts an
    # empty gateway every time, so the budget is per pull request.
    "eval": {
        "models": [],
        "max_budget": 1.0,
        "budget_duration": "1d",
        "rpm_limit": 150,
        "tpm_limit": 1_000_000,
    },
}


def call(base: str, master: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    request = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {master}", "Content-Type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(request, timeout=30) as reply:
        found: dict[str, Any] = json.load(reply)
        return found


def wait_until_ready(base: str, tries: int = 60) -> None:
    for _ in range(tries):
        try:
            urllib.request.urlopen(f"{base}/health/readiness", timeout=10).close()
            return
        except (urllib.error.URLError, OSError):
            time.sleep(5)
    raise SystemExit(f"LiteLLM at {base} did not get ready")


def upsert(base: str, master: str, name: str, value: str) -> str:
    alias = f"opspilot-{name}"
    limits = KEYS[name] | {"key_alias": alias, "metadata": {"managed_by": "app.llm_keys"}}
    try:
        call(base, master, f"/key/info?key={value}")
    except urllib.error.HTTPError as error:
        if error.code not in (400, 404):
            raise
        call(base, master, "/key/generate", limits | {"key": value})
        return f"{alias}: created"
    call(base, master, "/key/update", limits | {"key": value})
    return f"{alias}: updated"


def main(names: list[str]) -> None:
    base = get_settings().litellm_base_url.rstrip("/")
    if (master_key := get_settings().litellm_master_key) is None:
        raise SystemExit("LITELLM_MASTER_KEY is not set: only the master key may create keys")
    master = master_key.get_secret_value()
    wait_until_ready(base)
    for name in names:
        value = os.environ[f"LITELLM_KEY_{name.upper()}"]
        if not value.startswith("sk-"):
            raise SystemExit(f"LITELLM_KEY_{name.upper()} must start with sk-")
        print(upsert(base, master, name, value), flush=True)


if __name__ == "__main__":
    main(sys.argv[1:] or list(KEYS))
