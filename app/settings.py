"""Every setting of OpsPilot in one place, read from environment variables and checked at startup.

A wrong value, such as LLM_CALLS_PER_MINUTE=many, stops the program at once with the name of the
variable, instead of failing in the middle of somebody's incident. The names and what they mean
are in .env.example; here are their types, defaults and limits.

    from app.settings import get_settings
    get_settings().llm_model
"""

import json
from functools import lru_cache
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# For these an empty value has a meaning of its own: "switched off".
EMPTY_MEANS_OFF = {"attack_classifier_model", "reranker_model"}


class ClientKey(BaseModel):
    """One entry of API_KEYS: the hash of a client's key and its requests per minute."""

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    per_minute: int = Field(default=60, ge=0)


class Settings(BaseSettings):
    # Variables are matched by name without regard to case: llm_model reads LLM_MODEL.
    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    # --- The model gateway (LiteLLM) ---
    litellm_base_url: str = "http://localhost:4000"
    litellm_master_key: SecretStr | None = None
    litellm_api_key: SecretStr | None = None
    llm_model: str = "fast"
    judge_model: str = "judge"
    llm_calls_per_minute: int = Field(default=30, gt=0)
    request_timeout_seconds: float = Field(default=120, gt=0)

    # The address other agents reach this api at; its A2A card names it in full.
    public_url: str = "http://localhost:8000"

    # --- Who may call the api ---
    # NoDecode: the JSON is read below, so that an empty value means "no clients", not an error.
    api_keys: Annotated[dict[str, ClientKey], NoDecode] = {}
    opspilot_auth: Literal["on", "off"] = "on"

    # --- Search over runbooks ---
    weaviate_url: str = "http://localhost:8080"
    weaviate_grpc_port: int = Field(default=50051, gt=0, lt=65536)
    weaviate_api_key: SecretStr | None = None
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    search_alpha: float = Field(default=0.5, ge=0, le=1)
    search_chunks: int = Field(default=12, gt=0)
    reranker_model: str = ""
    rerank_candidates: int = Field(default=20, gt=0)

    # --- Safety ---
    attack_classifier_mode: Literal["off", "shadow", "enforce"] = "off"
    attack_classifier_model: str = "protectai/deberta-v3-base-prompt-injection-v2"
    attack_classifier_threshold: float = Field(default=0.9, ge=0, le=1)

    # --- Storage ---
    database_url: str | None = None
    incident_db: str = "data/incidents.db"
    checkpoint_db: str = "data/checkpoints.db"
    incident_table: str | None = None
    # The last copy to the archive when the api stops. It must end inside the pod's grace period
    # (terminationGracePeriodSeconds in app.yaml), after uvicorn's own wait for open requests.
    archive_shutdown_seconds: float = Field(default=10, gt=0)
    # Jobs, share claims and rate limits. LiteLLM's reply cache is a different Redis.
    redis_url: str | None = None

    # --- One investigation for many equal complaints ---
    share_incident_minutes: float = Field(default=15, ge=0)
    duplicate_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    duplicate_threshold: float = Field(default=0.82, ge=0, le=1)

    # --- Prompts, logs, traces, quality ---
    prompt_source: Literal["local", "files", "langfuse"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    otel_service_name: str = "opspilot-api"
    otel_exporter_otlp_endpoint: str | None = None
    online_eval_sample_rate: float = Field(default=0, ge=0, le=1)

    # --- The tools server and the cluster it reads ---
    mcp_url: str = "http://localhost:8001/mcp"
    mcp_host: str = "127.0.0.1"
    cluster_backend: Literal["fixtures", "kubernetes"] = "fixtures"
    cluster_namespace: str = "demo"
    prometheus_url: str | None = None

    # --- The eval scripts (eval/) ---
    eval_runs: int = Field(default=3, gt=0)
    eval_budget_usd: float = Field(default=1.0, gt=0)
    eval_run_name: str | None = None
    compare_models: str = "fast,selfhosted"
    compare_questions: int = Field(default=20, gt=0)
    selfhosted_usd_per_hour: float = Field(default=0, ge=0)
    opspilot_api_key: SecretStr | None = None
    # A client's own key, for scripts that call the api as a client (eval/a2a_peer.py).
    api_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None

    @field_validator("api_keys", mode="before")
    @classmethod
    def api_keys_from_json(cls, value: Any) -> Any:
        return json.loads(value) if isinstance(value, str) else value

    @model_validator(mode="before")
    @classmethod
    def empty_means_not_set(cls, values: Any) -> Any:
        """Docker Compose passes a variable nobody set as an empty text; treat it as absent."""
        if not isinstance(values, dict):
            return values
        return {
            name: value
            for name, value in values.items()
            if value != "" or name.lower() in EMPTY_MEANS_OFF
        }

    @model_validator(mode="before")
    @classmethod
    def any_case(cls, values: Any) -> Any:
        """LOG_LEVEL=info and OPSPILOT_AUTH=OFF are as good as the exact spelling."""
        if isinstance(values, dict):
            for name, change in (("log_level", str.upper), ("opspilot_auth", str.lower)):
                if isinstance(values.get(name), str):
                    values[name] = change(values[name])
        return values

    @property
    def gateway_key(self) -> str:
        """The api's own virtual key, or the master key on a laptop that has made none."""
        key = self.litellm_api_key or self.litellm_master_key
        if key is None:
            raise ValueError(
                "set LITELLM_API_KEY or LITELLM_MASTER_KEY: the model gateway needs one"
            )
        return key.get_secret_value()


@lru_cache
def get_settings() -> Settings:
    """Read and checked once. Call get_settings.cache_clear() after changing the environment."""
    return Settings()
