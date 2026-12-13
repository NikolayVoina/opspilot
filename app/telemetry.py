"""Metrics for Prometheus at /metrics, traces sent over OTLP to Tempo, one log line per request.

Every request records its duration, with the trace id attached as an exemplar, so a slow point on
a Grafana chart opens the trace that caused it. Langfuse adds its own span processor to the same
tracer provider and sends only the LLM spans to Langfuse.
"""

import time

import structlog
from fastapi import FastAPI, Request, Response
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import REGISTRY, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST
from prometheus_client.openmetrics import exposition as openmetrics
from starlette.middleware.base import RequestResponseEndpoint

from app import logs
from app.settings import get_settings

log = structlog.get_logger(__name__)

# Named as in the OpenTelemetry conventions for HTTP servers
REQUESTS = Histogram(
    "http_server_request_duration_seconds",
    "Time to answer a request",
    ["method", "route", "status"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120),
)
LLM_CALLS = Counter("opspilot_llm_calls_total", "Model calls", ["cache_hit"])
LLM_TOKENS = Counter("opspilot_llm_tokens_total", "Model tokens", ["direction"])
LLM_COST = Counter("opspilot_llm_cost_usd_total", "What the model calls cost, in USD")
INCIDENTS = Counter("opspilot_incidents_total", "Answers to POST /v1/incident", ["route", "shared"])
INVESTIGATIONS = Counter("opspilot_investigations_total", "Investigations actually run")
REJECTED = Counter("opspilot_requests_rejected_total", "Requests refused", ["reason"])
ONLINE_EVALS = Counter(
    "opspilot_online_evals_total", "Grades a judge model gave to live reports", ["metric", "passed"]
)
A2A_TASKS = Counter(
    "opspilot_a2a_tasks_total", "Tasks other agents gave us over A2A, by how they ended", ["state"]
)
FEEDBACK = Counter("opspilot_feedback_total", "What people said about a report", ["helpful"])
# How long the oldest finished incident has waited to be copied to DynamoDB. Zero when none wait.
GUARD_VERDICTS = Counter(
    "opspilot_guard_verdicts_total",
    "Guard verdicts on messages: who decided (judge, classifier, invalid_reply), and what the attack"
    " classifier said about the same message (off, attack, safe). In shadow mode, classifier=attack"
    " with verdict=allow, and classifier=safe with verdict=block, are where the two disagree",
    ["verdict", "decided_by", "classifier"],
)
UNARCHIVED_AGE = Gauge(
    "opspilot_unarchived_age_seconds",
    "Age of the oldest incident that is not yet in the archive (archived = false)",
)
UNARCHIVED = Gauge(
    "opspilot_unarchived_incidents",
    "Incidents saved in PostgreSQL and not yet copied to the archive",
)
ARCHIVE_FAILURES = Counter(
    "opspilot_archive_copy_failures_total",
    "Copies of one incident to the archive that failed; the row is tried again on the next pass",
)


def trace_id() -> str | None:
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def count_llm_call(cache_hit: bool, tokens_in: int, tokens_out: int, cost: float) -> None:
    LLM_CALLS.labels(cache_hit=str(cache_hit).lower()).inc()
    LLM_TOKENS.labels(direction="input").inc(tokens_in)
    LLM_TOKENS.labels(direction="output").inc(tokens_out)
    LLM_COST.inc(cost)


def setup(app: FastAPI) -> None:
    settings = get_settings()
    name = settings.otel_service_name
    logs.setup(name)
    # The exporter itself reads OTEL_EXPORTER_OTLP_ENDPOINT, the standard OpenTelemetry variable.
    if settings.otel_exporter_otlp_endpoint:
        provider = TracerProvider(resource=Resource.create({"service.name": name}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)

    @app.middleware("http")
    async def measure(request: Request, call_next: RequestResponseEndpoint) -> Response:
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            path = getattr(route, "path", "unmatched")
            seconds = time.perf_counter() - started
            if path != "/metrics":
                exemplar = {"trace_id": tid} if (tid := trace_id()) else None
                REQUESTS.labels(request.method, path, str(status)).observe(seconds, exemplar)
            # Kubernetes asks /health every few seconds; those lines would bury the rest.
            if path not in logs.PROBES:
                log.info(
                    "request",
                    method=request.method,
                    route=path,
                    status=status,
                    duration_ms=round(seconds * 1000),
                )

    @app.get("/metrics", include_in_schema=False)
    def metrics(request: Request) -> Response:
        # Exemplars exist only in the OpenMetrics format, which Prometheus asks for.
        if "application/openmetrics-text" in request.headers.get("accept", ""):
            return Response(
                openmetrics.generate_latest(REGISTRY), media_type=openmetrics.CONTENT_TYPE_LATEST
            )
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    # Added last, so it wraps the measuring above and its span is current there.
    FastAPIInstrumentor.instrument_app(app, excluded_urls="health,metrics")
    HTTPXClientInstrumentor().instrument()
