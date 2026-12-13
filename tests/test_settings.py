import pytest
from pydantic import ValidationError

from app.settings import Settings, get_settings


def test_defaults_work_with_nothing_set(monkeypatch):
    for name in ("LLM_MODEL", "LOG_LEVEL", "DATABASE_URL", "REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings()
    assert (settings.llm_model, settings.log_level) == ("fast", "INFO")
    assert settings.database_url is None and settings.redis_url is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LLM_CALLS_PER_MINUTE", "many"),
        ("LLM_CALLS_PER_MINUTE", "0"),
        ("SEARCH_ALPHA", "1.5"),
        ("ATTACK_CLASSIFIER_MODE", "sometimes"),
        ("CLUSTER_BACKEND", "nomad"),
        ("OPSPILOT_AUTH", "maybe"),
        ("API_KEYS", '{"demo": {"sha256": "not-a-hash"}}'),
        ("API_KEYS", "{broken json"),
    ],
)
def test_a_wrong_value_stops_the_start_and_names_the_variable(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises((ValidationError, ValueError)) as error:
        Settings()
    assert name.lower() in str(error.value).lower() or name == "API_KEYS"


def test_an_empty_variable_counts_as_not_set(monkeypatch):
    """Docker Compose passes `${NAME:-}` as an empty text."""
    for name in ("LLM_CALLS_PER_MINUTE", "API_KEYS", "DATABASE_URL", "LITELLM_API_KEY"):
        monkeypatch.setenv(name, "")
    settings = Settings()
    assert settings.llm_calls_per_minute == 30
    assert settings.api_keys == {}
    assert settings.database_url is None and settings.litellm_api_key is None


def test_an_empty_model_name_switches_that_model_off(monkeypatch):
    monkeypatch.setenv("ATTACK_CLASSIFIER_MODEL", "")
    assert Settings().attack_classifier_model == ""


def test_case_does_not_matter_where_it_should_not(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("OPSPILOT_AUTH", "OFF")
    settings = Settings()
    assert (settings.log_level, settings.opspilot_auth) == ("DEBUG", "off")


def test_client_keys_are_read_from_json(monkeypatch):
    monkeypatch.setenv("API_KEYS", '{"demo": {"sha256": "' + "a" * 64 + '", "per_minute": 5}}')
    key = Settings().api_keys["demo"]
    assert (key.sha256, key.per_minute) == ("a" * 64, 5)


def test_the_gateway_key_is_the_virtual_key_or_else_the_master_key(monkeypatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-master")
    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    assert Settings().gateway_key == "sk-master"
    monkeypatch.setenv("LITELLM_API_KEY", "sk-virtual")
    assert Settings().gateway_key == "sk-virtual"
    monkeypatch.delenv("LITELLM_MASTER_KEY")
    monkeypatch.delenv("LITELLM_API_KEY")
    with pytest.raises(ValueError, match="LITELLM_MASTER_KEY"):
        _ = Settings().gateway_key


def test_secrets_are_not_printed(monkeypatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-very-secret")
    assert "sk-very-secret" not in repr(Settings())


def test_settings_are_read_once(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "first")
    assert get_settings().llm_model == "first"
    monkeypatch.setenv("LLM_MODEL", "second")
    assert get_settings().llm_model == "first"
    get_settings.cache_clear()
    assert get_settings().llm_model == "second"
