"""Logs as JSON on stdout: one object per line, with the ids that join it to a trace and an incident.

The program only prints. Kubernetes keeps what a container prints, Alloy reads it from there and
sends it to Loki, so the lines outlive the pod. Lines from libraries (uvicorn, httpx, our own
modules that use `logging`) pass through the same formatter and look the same.
"""

import logging
import sys
from typing import Any, TextIO

import structlog
from loguru import logger as loguru_logger
from opentelemetry import trace
from structlog.types import EventDict, Processor

from app.settings import get_settings

PROBES = ("/health", "/livez", "/readyz", "/metrics")


def add_trace(_logger: Any, _method: str, event: EventDict) -> EventDict:
    """The ids of the request being handled, so Grafana can jump from a log line to its trace."""
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event["trace_id"] = format(context.trace_id, "032x")
        event["span_id"] = format(context.span_id, "016x")
    return event


def setup(service: str, stream: TextIO | None = None) -> None:
    def add_service(_logger: Any, _method: str, event: EventDict) -> EventDict:
        event["service"] = service
        # uvicorn adds a second copy of its message, with terminal colour codes.
        event.pop("color_message", None)
        return event

    shared: list[Processor] = [
        # What bind_contextvars set for this request, such as incident_id
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.ExtraAdder(),
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="time"),
        add_service,
        add_trace,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
    )
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.EventRenamer("message"),
                structlog.processors.JSONRenderer(ensure_ascii=False),
            ],
        )
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(get_settings().log_level)
    # uvicorn brings its own plain-text handlers; its lines go through ours instead.
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    # fastembed logs with loguru, which prints plain text on its own; hand its lines to `logging`.
    loguru_logger.remove()
    loguru_logger.add(
        lambda m: logging.getLogger(m.record["name"]).log(
            m.record["level"].no, m.record["message"]
        ),
        format="{message}",
    )
    # One line per request is written by app/telemetry.py, with the route and the trace id.
    logging.getLogger("uvicorn.access").disabled = True
    # Every call to LiteLLM, Langfuse and the tools would be a line; the trace already shows them.
    logging.getLogger("httpx").setLevel(logging.WARNING)
