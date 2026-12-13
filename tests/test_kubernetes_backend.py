"""The Kubernetes backend against a fake API, and against a real cluster when CI has one."""

import os
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from kubernetes import client
from kubernetes.client import ApiException

from mcp_server.kubernetes_backend import KubernetesBackend

T0 = datetime(2026, 12, 12, tzinfo=UTC)


def status(waiting=None, restarts=0, last=None, ready=False, name="app"):
    state = NS(waiting=NS(reason=waiting) if waiting else None, terminated=None)
    return NS(
        name=name,
        state=state,
        restart_count=restarts,
        ready=ready,
        last_state=NS(terminated=NS(exit_code=last[0], reason=last[1]) if last else None),
    )


def pod(name, phase="Running", statuses=(), memory="64Mi"):
    limits = {"memory": memory} if memory else None
    return NS(
        metadata=NS(name=name),
        status=NS(phase=phase, container_statuses=list(statuses)),
        spec=NS(containers=[NS(resources=NS(limits=limits))]),
    )


class FakeCore:
    def __init__(self):
        self.pods = [
            pod("payments-api-7c9d", statuses=[status("CrashLoopBackOff", 14, (1, "Error"))]),
            pod("checkout-web-6d4f", "Pending", [status("ImagePullBackOff")]),
            pod("catalog-api-84c7", statuses=[status(ready=True)]),
        ]
        self.logs = {("payments-api-7c9d", True): "INFO start\nERROR DB_PASSWORD is not set\n"}

    def list_namespaced_pod(self, namespace):
        return NS(items=self.pods)

    def list_namespaced_event(self, namespace, field_selector):
        name = field_selector.split("=")[1]
        events = [
            NS(
                message=f"{name}: Back-off {n}",
                last_timestamp=T0.replace(minute=n),
                event_time=None,
                metadata=NS(creation_timestamp=T0),
            )
            for n in (7, 1, 5)
        ]
        return NS(items=events)

    def read_namespaced_pod_log(self, name, namespace, tail_lines, previous, container=None):
        if name.startswith("checkout"):
            raise ApiException(status=400)
        if container:
            return self.logs.get((name, container, previous), "")
        return self.logs.get((name, previous), "")


class FakeMetrics:
    def get_namespaced_custom_object(self, group, version, namespace, plural, name):
        if name.startswith("checkout"):
            raise ApiException(status=404)
        if "mesh" in name:
            return {
                "containers": [
                    {"name": "istio-proxy", "usage": {"memory": "1024Ki", "cpu": "1000000n"}},
                    {"name": "payments", "usage": {"memory": "40960Ki", "cpu": "11000000n"}},
                ]
            }
        return {"containers": [{"name": "app", "usage": {"memory": "41984Ki", "cpu": "12345678n"}}]}


@pytest.fixture
def backend():
    found = KubernetesBackend("demo", client.ApiClient())
    found.core, found.custom = FakeCore(), FakeMetrics()
    return found


def test_status_of_a_crashing_pod(backend):
    found = backend.pod_status("payments-api")
    assert found["pod"] == "payments-api-7c9d"
    assert found["status"] | {"events": None} == {
        "namespace": "demo",
        "phase": "Running",
        "ready": False,
        "restarts": 14,
        "state": "CrashLoopBackOff",
        "last_exit_code": 1,
        "last_reason": "Error",
        "events": None,
    }
    assert found["status"]["events"][-1].endswith("Back-off 7")


def test_all_pods_and_an_unknown_one(backend):
    assert backend.pod_status(None)["pods"] == {
        "payments-api-7c9d": "CrashLoopBackOff",
        "checkout-web-6d4f": "ImagePullBackOff",
        "catalog-api-84c7": "Running",
    }
    assert "catalog-api-84c7" in backend.pod_status("nope")["known_pods"]


def test_logs_of_a_crashed_run_and_of_a_pod_that_never_started(backend):
    assert backend.pod_logs("payments-api", 1)["logs"] == ["ERROR DB_PASSWORD is not set"]
    assert backend.pod_logs("checkout-web", 50)["logs"] == []


def test_metrics(backend):
    assert backend.metrics("payments-api", "memory_mib")["metrics"] == {"memory_mib": [41]}
    assert backend.metrics("payments-api", "cpu_millicores")["metrics"] == {"cpu_millicores": [12]}
    assert backend.metrics("payments-api", "memory_limit_mib")["metrics"] == {
        "memory_limit_mib": [64]
    }
    assert backend.metrics("checkout-web", "memory_mib")["metrics"] == {"memory_mib": []}


def test_a_prefix_that_matches_two_pods_is_not_a_choice(backend):
    backend.core.pods.append(pod("payments-api-aaaa", statuses=[status(ready=True)]))
    found = backend.pod_status("payments-api")
    assert "error" in found
    assert found["known_pods"] == ["payments-api-7c9d", "payments-api-aaaa"]
    assert backend.pod_status("payments-api-7c9d")["pod"] == "payments-api-7c9d"


def test_a_sidecar_is_not_reported_as_the_application(backend):
    sidecar = NS(name="istio-proxy", resources=NS(limits={"memory": "16Mi"}))
    app = NS(name="payments", resources=NS(limits={"memory": "512Mi"}))
    backend.core.pods.append(
        NS(
            metadata=NS(name="payments-api-mesh"),
            status=NS(
                phase="Running",
                container_statuses=[
                    status(ready=True, name="istio-proxy"),
                    status("OOMKilled", 4, (137, "OOMKilled"), name="payments"),
                ],
            ),
            spec=NS(containers=[sidecar, app]),
        )
    )
    backend.core.logs[("payments-api-mesh", "payments", True)] = "FATAL out of memory\n"
    found = backend.pod_status("payments-api-mesh")
    names = [c["name"] for c in found["status"]["containers"]]
    assert names == ["istio-proxy", "payments"]
    assert "state" not in found["status"]
    assert found["status"]["containers"][1]["last_reason"] == "OOMKilled"
    logs = backend.pod_logs("payments-api-mesh", 5)["logs"]
    assert logs["payments"] == ["FATAL out of memory"]
    assert "istio-proxy" in logs
    limit = backend.metrics("payments-api-mesh", "memory_limit_mib")
    assert limit["metrics"]["memory_limit_mib"] == [528]
    assert limit["containers"]["payments"] == [512]
    assert limit["containers"]["istio-proxy"] == [16]
    usage = backend.metrics("payments-api-mesh", "memory_mib")
    assert usage["metrics"]["memory_mib"] == [41]
    assert usage["containers"]["istio-proxy"] == [1]
    assert usage["containers"]["payments"] == [40]


def test_mcp_egress_is_not_open_to_the_internet():
    """The mcp pod reaches the Kubernetes API by its exact addresses, not a range on 443.
    The rendered rules are checked on a real cluster in .github/workflows/chart.yml."""
    import re
    from pathlib import Path

    text = Path("deploy/helm/opspilot/templates/network.yaml").read_text(encoding="utf-8")
    mcp = next(part for part in text.split("---") if "\n  name: mcp\n" in part)
    rules = "\n".join(line for line in mcp.splitlines() if not line.strip().startswith("#"))
    assert "opspilot.kubeApi" in rules
    assert "ipBlock" not in rules and "opspilot.web" not in rules
    # The helper itself: one host per rule, never a range.
    start = text.index('define "opspilot.kubeApi"')
    helper = text[start : text.index("{{- define", start)]
    cidrs = re.findall(r"cidr: (.+?) \} \}", helper)
    assert cidrs == ["{{ index $parts 0 }}/32"]


def test_fixtures_do_not_pick_one_of_two_prefix_matches(tmp_path):
    import json

    from mcp_server.backend import FixtureBackend

    pods = {
        "payments-api-aaa": {
            "status": {"state": "Running"},
            "logs": ["a"],
            "metrics": {"memory_mib": [1]},
        },
        "payments-api-bbb": {
            "status": {"state": "Pending"},
            "logs": ["b"],
            "metrics": {"memory_mib": [2]},
        },
    }
    path = tmp_path / "cluster.json"
    path.write_text(json.dumps(pods), encoding="utf-8")
    backend = FixtureBackend(path)
    found = backend.pod_status("payments-api")
    assert found["known_pods"] == ["payments-api-aaa", "payments-api-bbb"]
    assert backend.pod_status("payments-api-bbb")["status"]["state"] == "Pending"


needs_cluster = pytest.mark.skipif(
    "TEST_KUBE_TOKEN" not in os.environ, reason="needs the demo namespace in a real cluster"
)


def as_the_mcp_server() -> client.ApiClient:
    """The API with the mcp ServiceAccount's own token, so the test also checks its Role."""
    from kubernetes import config

    config.load_kube_config()
    settings = client.Configuration.get_default_copy()
    settings.api_key = {"authorization": "Bearer " + os.environ["TEST_KUBE_TOKEN"]}
    settings.cert_file = settings.key_file = None
    return client.ApiClient(settings)


@needs_cluster
def test_the_demo_services_are_broken_as_intended():
    backend = KubernetesBackend("demo", as_the_mcp_server())
    pods = backend.pod_status(None)["pods"]
    assert {name.rsplit("-", 2)[0] for name in pods} == {
        "payments-api",
        "report-worker",
        "catalog-api",
        "checkout-web",
    }
    payments = backend.pod_status("payments-api")["status"]
    assert payments["restarts"] >= 1 and payments["last_exit_code"] == 1
    assert any("DB_PASSWORD" in line for line in backend.pod_logs("payments-api", 20)["logs"])
    assert backend.pod_status("report-worker")["status"]["last_reason"] == "OOMKilled"
    checkout = backend.pod_status("checkout-web")["status"]
    assert checkout["state"] in {"ErrImagePull", "ImagePullBackOff"}
    assert backend.metrics("report-worker", "memory_limit_mib")["metrics"] == {
        "memory_limit_mib": [128]
    }


@needs_cluster
def test_the_mcp_server_may_only_read_its_namespace():
    api = as_the_mcp_server()
    for forbidden in (
        lambda: client.CoreV1Api(api).list_namespaced_secret("demo"),
        lambda: client.CoreV1Api(api).list_namespaced_pod("opspilot"),
        lambda: client.CoreV1Api(api).delete_namespaced_pod("x", "demo"),
        lambda: client.AppsV1Api(api).list_namespaced_deployment("demo"),
    ):
        with pytest.raises(ApiException) as refused:
            forbidden()
        assert refused.value.status == 403


def test_metrics_history_from_prometheus(backend, monkeypatch):
    asked = {}

    def answer(url, params, timeout):
        asked.update(params, url=url)
        values = [[0, "40.2"], [60, "41.7"], [120, "300"]]
        return NS(
            raise_for_status=lambda: None, json=lambda: {"data": {"result": [{"values": values}]}}
        )

    monkeypatch.setattr("mcp_server.kubernetes_backend.httpx.get", answer)
    backend.prometheus = "http://prometheus:9090"
    found = backend.metrics("payments-api", "memory_mib")["metrics"]
    assert found == {"memory_mib": [40, 42, 300]}
    assert 'pod="payments-api-7c9d"' in asked["query"] and asked["step"] == 60
