"""The Kubernetes backend against a fake API, and against a real cluster when CI has one."""

import os
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from kubernetes import client
from kubernetes.client import ApiException

from mcp_server.kubernetes_backend import KubernetesBackend

T0 = datetime(2026, 12, 12, tzinfo=UTC)


def status(waiting=None, restarts=0, last=None, ready=False):
    state = NS(waiting=NS(reason=waiting) if waiting else None, terminated=None)
    return NS(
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

    def read_namespaced_pod_log(self, name, namespace, tail_lines, previous):
        if name.startswith("checkout"):
            raise ApiException(status=400)
        return self.logs.get((name, previous), "")


class FakeMetrics:
    def get_namespaced_custom_object(self, group, version, namespace, plural, name):
        if name.startswith("checkout"):
            raise ApiException(status=404)
        return {"containers": [{"usage": {"memory": "41984Ki", "cpu": "12345678n"}}]}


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
