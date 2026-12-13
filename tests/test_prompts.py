from types import SimpleNamespace

from langfuse.api import NotFoundError

from app import prompts


class FakeLangfuse:
    def __init__(self, texts):
        self.texts, self.created, self.labelled = texts, [], []

    def get_prompt(self, name, label, cache_ttl_seconds):
        if (name, label) not in self.texts:
            raise NotFoundError(body=None)
        return SimpleNamespace(prompt=self.texts[name, label], version=7)

    def create_prompt(self, name, prompt, labels):
        self.created.append((name, labels))
        return SimpleNamespace(version=1)

    def update_prompt(self, name, version, new_labels):
        self.labelled.append((name, version, new_labels))


def publish(monkeypatch, texts):
    fake = FakeLangfuse(texts)
    monkeypatch.setattr(prompts, "NAMES", ("router",))
    monkeypatch.setattr(prompts, "get_client", lambda: fake)
    prompts.publish("production")
    return fake


def test_staged_prompt_is_promoted_without_a_new_version(monkeypatch):
    texts = {
        ("opspilot-router", "production"): "old",
        ("opspilot-router", "staging"): prompts.local_prompt("router"),
    }
    fake = publish(monkeypatch, texts)
    assert fake.labelled == [("opspilot-router", 7, ["production"])] and not fake.created


def test_unknown_prompt_is_added_and_a_live_one_left_alone(monkeypatch):
    assert publish(monkeypatch, {}).created == [("opspilot-router", ["production"])]
    live = {("opspilot-router", "production"): prompts.local_prompt("router")}
    fake = publish(monkeypatch, live)
    assert not fake.created and not fake.labelled
