"""The key script creates a key once, then only updates its limits."""

import io
import json
import urllib.error
from pathlib import Path

import pytest

from app import llm_keys


class FakeLiteLLM:
    def __init__(self):
        self.keys: dict[str, dict] = {}
        self.calls: list[str] = []

    def __call__(self, base, master, path, body=None):
        self.calls.append(path.split("?")[0])
        if path.startswith("/key/info"):
            key = path.split("key=")[1]
            if key not in self.keys:
                raise urllib.error.HTTPError(path, 404, "not found", {}, io.BytesIO())  # type: ignore[arg-type]
            return {"info": self.keys[key]}
        if path in ("/key/generate", "/key/update"):
            self.keys[body["key"]] = body
        return {}


@pytest.fixture
def litellm(monkeypatch):
    fake = FakeLiteLLM()
    monkeypatch.setattr(llm_keys, "call", fake)
    monkeypatch.setattr(llm_keys, "wait_until_ready", lambda base: None)
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-master")
    monkeypatch.setenv("LITELLM_KEY_APP", "sk-app")
    monkeypatch.setenv("LITELLM_KEY_EVAL", "sk-eval")
    return fake


def test_keys_are_created_then_updated(litellm):
    llm_keys.main(["app", "eval"])
    llm_keys.main(["app"])
    assert litellm.calls.count("/key/generate") == 2
    assert litellm.calls.count("/key/update") == 1
    app = litellm.keys["sk-app"]
    assert app["key_alias"] == "opspilot-app" and app["models"] == [
        "fast",
        "fast-bedrock",
        "fast-backup",
        "selfhosted",
        "judge",
    ]
    assert app["max_budget"] > 0 and app["rpm_limit"] > 0


def test_the_eval_key_stops_at_one_dollar(litellm):
    llm_keys.main(["eval"])
    assert litellm.keys["sk-eval"]["max_budget"] == 1.0


def test_a_key_must_look_like_one(litellm, monkeypatch):
    monkeypatch.setenv("LITELLM_KEY_APP", "hello")
    with pytest.raises(SystemExit):
        llm_keys.main(["app"])


def test_the_config_has_a_fallback_and_a_database():
    import yaml

    config = yaml.safe_load(Path("litellm/config.yaml").read_text(encoding="utf-8"))
    names = {m["model_name"] for m in config["model_list"]}
    fallbacks = config["router_settings"]["fallbacks"]
    # Another provider first, then an older model; every fallback is a real model.
    assert {"fast": ["fast-bedrock", "fast-backup"]} in fallbacks
    assert {"fast-bedrock", "fast-backup"} <= names
    assert config["general_settings"]["database_url"] == "os.environ/DATABASE_URL"
    json.dumps(config)


def test_bedrock_model_is_the_one_the_server_role_may_call():
    """The IAM role allows exactly one Bedrock inference profile; the gateway must use that one,
    or the fallback fails with AccessDenied only on the day it is needed."""
    import re

    import yaml

    config = yaml.safe_load(Path("litellm/config.yaml").read_text(encoding="utf-8"))
    bedrock = [
        m["litellm_params"]["model"]
        for m in config["model_list"]
        if m["litellm_params"]["model"].startswith("bedrock/")
    ]
    terraform = Path("infra/cluster/main.tf").read_text(encoding="utf-8")
    allowed = re.search(
        r'variable "bedrock_inference_profile" \{.*?default\s*=\s*"([^"]+)"', terraform, re.S
    )
    assert allowed and bedrock == [f"bedrock/converse/{allowed.group(1)}"]
    # EU profile: requests stay in EU Regions.
    assert allowed.group(1).startswith("eu.")


def test_the_gateway_does_not_wake_the_gpu_by_itself():
    """LiteLLM's model-info refresh calls /v1/models on the RunPod endpoint every 5 minutes, and each
    call starts a GPU worker. With it on, the worker never went idle and billed all day."""
    import yaml

    config = yaml.safe_load(Path("litellm/config.yaml").read_text(encoding="utf-8"))
    assert config["general_settings"]["disable_model_info_refresh"] is True
