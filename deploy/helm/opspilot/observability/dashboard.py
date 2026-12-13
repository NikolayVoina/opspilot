"""python deploy/helm/opspilot/observability/dashboard.py: writes opspilot-dashboard.json.

The dashboard is written here as code and checked in as JSON, which Grafana loads at start.
tests/test_observability.py fails when the JSON is older than this file.
"""

import json
from pathlib import Path

HERE = Path(__file__).parent
ANSWERS = 'route=~"/v1/ask|/v1/incident"'


def panel(title, exprs, unit="short", kind="timeseries", width=12, legend="{{route}}", **extra):
    targets = [
        {
            "datasource": {"type": "prometheus", "uid": "prometheus"},
            "refId": chr(65 + n),
            "expr": expr,
            "legendFormat": label,
            "exemplar": kind == "timeseries",
        }
        for n, (expr, label) in enumerate(exprs if isinstance(exprs, list) else [(exprs, legend)])
    ]
    return {
        "title": title,
        "type": kind,
        "targets": targets,
        "gridPos": {"w": width, "h": 8},
        "datasource": {"type": "prometheus", "uid": "prometheus"},
        "fieldConfig": {"defaults": {"unit": unit, **extra}, "overrides": []},
    }


def logs_panel(title, expr, kind="logs", width=24, legend=""):
    loki = {"type": "loki", "uid": "loki"}
    return {
        "title": title,
        "type": kind,
        "datasource": loki,
        "gridPos": {"w": width, "h": 8},
        "targets": [{"datasource": loki, "refId": "A", "expr": expr, "legendFormat": legend}],
        "options": {"showTime": True, "sortOrder": "Descending"} if kind == "logs" else {},
        "fieldConfig": {"defaults": {}, "overrides": []},
    }


def dashboard() -> dict:
    count = "http_server_request_duration_seconds_count"
    panels = [
        panel(
            "Error budget left this week (SLO: 99% of answers succeed)",
            f'1 - (sum(increase({count}{{{ANSWERS},status=~"5.."}}[7d]))'
            f" / sum(increase({count}{{{ANSWERS}}}[7d]))) / 0.01",
            unit="percentunit",
            kind="stat",
            width=6,
            min=0,
            max=1,
            legend="",
        ),
        panel(
            "Failed answers",
            "opspilot:request_errors:ratio_rate5m",
            unit="percentunit",
            width=6,
            legend="share failing",
        ),
        panel("Slowest 5% of answers", "opspilot:request_duration:p95_15m", unit="s"),
        panel("Requests per second", f"sum by (route) (rate({count}[5m]))", unit="reqps"),
        panel(
            "Reports: shared versus investigated",
            [
                (
                    "sum by (shared) (rate(opspilot_incidents_total[5m]))",
                    "answers, shared={{shared}}",
                ),
                ("rate(opspilot_investigations_total[5m])", "investigations run"),
            ],
            unit="reqps",
        ),
        panel(
            "Model calls by cache",
            "sum by (cache_hit) (rate(opspilot_llm_calls_total[5m]))",
            unit="reqps",
            legend="cache hit: {{cache_hit}}",
        ),
        panel(
            "Model cost per hour",
            "increase(opspilot_llm_cost_usd_total[1h])",
            unit="currencyUSD",
            legend="USD in the last hour",
        ),
        panel(
            "Memory of the demo services",
            'sum by (pod) (container_memory_working_set_bytes{namespace="demo",container!=""})',
            unit="bytes",
            legend="{{pod}}",
        ),
        panel(
            "Alerts firing",
            'ALERTS{alertstate="firing"}',
            kind="table",
            width=12,
            legend="{{alertname}}",
        ),
        panel(
            "Live reports that pass the judge",
            'sum by (metric) (increase(opspilot_online_evals_total{passed="true"}[24h]))'
            " / sum by (metric) (increase(opspilot_online_evals_total[24h]))",
            unit="percentunit",
            width=6,
            legend="{{metric}}",
            min=0,
            max=1,
        ),
        panel(
            "What people say about reports",
            "sum by (helpful) (increase(opspilot_feedback_total[24h]))",
            width=6,
            legend="helpful: {{helpful}}",
        ),
        logs_panel(
            "Warnings and errors in the logs, per 5 minutes",
            'sum by (app) (count_over_time({level=~"warning|error|critical"}[5m]))',
            kind="timeseries",
            width=12,
            legend="{{app}}",
        ),
        logs_panel(
            "What the agents did: the step journal",
            '{app="api"} | json | message="agent_step"'
            ' | line_format "{{.incident_id}} {{.node}}: {{.step}}"',
        ),
    ]
    for n, p in enumerate(panels):
        p["id"] = n + 1
    return {
        "uid": "opspilot",
        "title": "OpsPilot",
        "schemaVersion": 41,
        "refresh": "30s",
        "time": {"from": "now-6h", "to": "now"},
        "tags": ["opspilot"],
        "panels": panels,
    }


def render() -> str:
    return json.dumps(dashboard(), indent=2) + "\n"


if __name__ == "__main__":
    (HERE / "opspilot-dashboard.json").write_text(render(), encoding="utf-8", newline="\n")
