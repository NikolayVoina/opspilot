"""Every log line is one JSON object, and carries the ids that tie it to a trace and an incident."""

import logging

import structlog
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider

from app import main
from tests.test_incident import log_lines  # noqa: F401


def test_a_library_line_gets_the_trace_and_the_incident(log_lines):  # noqa: F811
    tracer = TracerProvider().get_tracer("test")
    incident = structlog.contextvars.bound_contextvars(incident_id="abc")
    with tracer.start_as_current_span("request") as span, incident:
        logging.getLogger("some.library").warning("disk is %s", "full")
    (line,) = log_lines()
    assert line["message"] == "disk is full"
    assert line["level"] == "warning" and line["logger"] == "some.library"
    assert line["incident_id"] == "abc"
    assert line["trace_id"] == format(span.get_span_context().trace_id, "032x")
    assert line["time"].endswith("Z")


def test_an_error_keeps_its_traceback_on_one_line(log_lines):  # noqa: F811
    try:
        raise ValueError("bad")
    except ValueError:
        logging.getLogger("x").exception("failed")
    (line,) = log_lines()
    assert "ValueError: bad" in line["exception"]


def test_each_request_is_one_line_but_health_checks_are_none(log_lines):  # noqa: F811
    client = TestClient(main.app)
    client.get("/health")
    client.get("/no-such-page")
    (line,) = [x for x in log_lines() if x["message"] == "request"]
    assert (line["method"], line["route"], line["status"]) == ("GET", "unmatched", 404)
    assert line["duration_ms"] >= 0
