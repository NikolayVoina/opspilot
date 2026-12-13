"""The dashboard JSON is up to date, and everything it and the alerts read exists."""

import importlib.util
import re
from pathlib import Path

import structlog
import yaml

from app import telemetry
from tests.test_incident import log_lines  # noqa: F401

HERE = Path("deploy/helm/opspilot/observability")
# Made by Prometheus itself or by the kubelet, not by our code
EXTERNAL = {
    "up",
    "ALERTS",
    "container_memory_working_set_bytes",
    "container_cpu_usage_seconds_total",
    "container_oom_events_total",
}


def load_generator():
    spec = importlib.util.spec_from_file_location("dashboard", HERE / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_dashboard_json_is_generated_from_the_code():
    expected = load_generator().render()
    assert (HERE / "opspilot-dashboard.json").read_text(encoding="utf-8") == expected, (
        "run python deploy/helm/opspilot/observability/dashboard.py"
    )


def names_in(expr: str) -> set[str]:
    """Series names: words that are not functions, labels, ranges or label values."""
    expr = re.sub(r'\{[^}]*\}|\[[^\]]*\]|\b(by|without)\s*\([^)]*\)|"[^"]*"', " ", expr)
    words = re.findall(r"[a-zA-Z_:][a-zA-Z0-9_:]*(?!\s*\(|[a-zA-Z0-9_:])", expr)
    return {w for w in words if "_" in w or w in EXTERNAL}


def test_every_series_that_is_read_is_written_somewhere():
    ours = {m._name for m in vars(telemetry).values() if hasattr(m, "_name")}
    ours |= (
        {f"{n}_count" for n in ours} | {f"{n}_bucket" for n in ours} | {f"{n}_total" for n in ours}
    )
    rules = yaml.safe_load((HERE / "rules.yml").read_text(encoding="utf-8"))
    recorded = {r["record"] for g in rules["groups"] for r in g["rules"] if "record" in r}
    exprs = [r["expr"] for g in rules["groups"] for r in g["rules"]]
    panels = load_generator().dashboard()["panels"]
    # Panels that read logs from Loki are checked below, not here.
    exprs += [
        t["expr"] for p in panels for t in p["targets"] if t["datasource"]["uid"] == "prometheus"
    ]
    for expr in exprs:
        unknown = names_in(expr) - ours - recorded - EXTERNAL
        assert not unknown, (expr, unknown)


def test_what_the_log_panels_filter_on_is_what_the_programs_print(log_lines):  # noqa: F811
    """Alloy turns `level` into a label and the ids into metadata; the dashboard reads `message`."""
    structlog.get_logger("app.graph").warning("agent_step", incident_id="abc")
    (line,) = log_lines()
    alloy = (HERE / "config.alloy").read_text(encoding="utf-8")
    for key in ("level", "incident_id", "trace_id"):
        assert re.search(rf'{key}\s*= "{key}"', alloy), key
    assert line["level"] == "warning" and line["message"] == "agent_step"
    queries = [
        t["expr"]
        for p in load_generator().dashboard()["panels"]
        for t in p["targets"]
        if t["datasource"]["uid"] == "loki"
    ]
    assert any('level=~"warning|error|critical"' in q for q in queries)
    assert any('message="agent_step"' in q for q in queries)
