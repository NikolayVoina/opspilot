"""Cluster facts from the Kubernetes API, read with a ServiceAccount that may only read.

Its Role (deploy/helm/opspilot/templates/demo.yaml) allows pods, their logs, events and
metrics in one namespace, and nothing else.
"""

import time
from typing import Any

import httpx
from kubernetes import client, config
from kubernetes.client import ApiException
from kubernetes.utils import parse_quantity

from app.settings import get_settings
from mcp_server.backend import Metric

MIB = 2**20
# The last 15 minutes, one value a minute, oldest first, as in the fixtures
HISTORY = {
    "memory_mib": 'sum(container_memory_working_set_bytes{{namespace="{ns}",pod="{pod}",container!=""}}) / 2^20',
    "cpu_millicores": 'sum(rate(container_cpu_usage_seconds_total{{namespace="{ns}",pod="{pod}",container!=""}}[2m])) * 1000',
}


def connect() -> client.ApiClient:
    """Inside a pod, with the pod's own ServiceAccount; elsewhere, with the kubeconfig."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return client.ApiClient()


def container_state(status: Any) -> tuple[str, Any]:
    """`CrashLoopBackOff`, `Running` and the like, and the last finished run if there was one."""
    if status is None:
        return "Pending", None
    state = status.state
    if state.waiting:
        name = state.waiting.reason or "Waiting"
    elif state.terminated:
        name = state.terminated.reason or "Terminated"
    else:
        name = "Running"
    return name, status.last_state.terminated if status.last_state else None


class KubernetesBackend:
    name = "kubernetes"

    def __init__(
        self, namespace: str, api: client.ApiClient | None = None, prometheus: str | None = None
    ):
        api = api or connect()
        self.namespace = namespace
        self.prometheus = prometheus or get_settings().prometheus_url
        # Any: the replies are read field by field, and every field may be None.
        self.core: Any = client.CoreV1Api(api)
        self.custom: Any = client.CustomObjectsApi(api)

    def _pods(self) -> dict[str, Any]:
        found = self.core.list_namespaced_pod(self.namespace).items
        return {p.metadata.name: p for p in found}

    def _find(self, pod: str) -> tuple[Any, dict[str, Any]]:
        """Exact name first, then a name prefix, so `payments-api` finds `payments-api-7c9d`."""
        pods = self._pods()
        name = (
            pod
            if pod in pods
            else next((p for p in sorted(pods) if pod and p.startswith(pod)), None)
        )
        if name is None:
            return None, {"error": f"pod {pod!r} not found", "known_pods": sorted(pods)}
        return pods[name], {"pod": name}

    def _state(self, pod: Any) -> str:
        statuses = pod.status.container_statuses or []
        return (
            container_state(statuses[0] if statuses else None)[0] if statuses else pod.status.phase
        )

    def pod_status(self, pod: str | None) -> dict[str, Any]:
        if not pod:
            return {"pods": {name: self._state(p) for name, p in self._pods().items()}}
        found, result = self._find(pod)
        if found is None:
            return result
        statuses = found.status.container_statuses or []
        status = statuses[0] if statuses else None
        state, last = container_state(status)
        selector = f"involvedObject.name={found.metadata.name}"
        events = self.core.list_namespaced_event(self.namespace, field_selector=selector).items
        events.sort(key=lambda e: e.last_timestamp or e.event_time or e.metadata.creation_timestamp)
        return result | {
            "status": {
                "namespace": self.namespace,
                "phase": found.status.phase,
                "ready": bool(status and status.ready),
                "restarts": status.restart_count if status else 0,
                "state": state if status else found.status.phase,
                "last_exit_code": last.exit_code if last else None,
                "last_reason": last.reason if last else None,
                "events": [e.message for e in events[-5:]],
            }
        }

    def pod_logs(self, pod: str, lines: int) -> dict[str, Any]:
        found, result = self._find(pod)
        if found is None:
            return result
        name, lines = found.metadata.name, max(1, lines)
        statuses = found.status.container_statuses or []
        restarted = bool(statuses and statuses[0].restart_count)
        text = ""
        # A crashed container's own words are in its previous run.
        for previous in (False, True) if restarted else (False,):
            try:
                text = self.core.read_namespaced_pod_log(
                    name, self.namespace, tail_lines=lines, previous=previous
                )
            except ApiException as e:
                if e.status != 400:  # 400: the container has not started yet
                    raise
            if text.strip():
                break
        return result | {"logs": text.splitlines()[-lines:]}

    def history(self, pod: str, metric: Metric) -> list[int] | None:
        """From Prometheus; None when it is not there or does not answer."""
        if not self.prometheus or metric not in HISTORY:
            return None
        now = time.time()
        query = HISTORY[metric].format(ns=self.namespace, pod=pod)
        params: dict[str, str | float] = {
            "query": query,
            "start": now - 900,
            "end": now,
            "step": 60,
        }
        try:
            reply = httpx.get(f"{self.prometheus}/api/v1/query_range", params=params, timeout=5)
            reply.raise_for_status()
            series = reply.json()["data"]["result"]
        except (httpx.HTTPError, KeyError, ValueError):
            return None
        return [round(float(v)) for _, v in series[0]["values"]] if series else []

    def metrics(self, pod: str, metric: Metric) -> dict[str, Any]:
        """The last 15 minutes from Prometheus, or else the current value from metrics-server.

        The limit comes from the pod's own settings."""
        found, result = self._find(pod)
        if found is None:
            return result
        if metric == "memory_limit_mib":
            limits = found.spec.containers[0].resources.limits or {}
            value = [round(parse_quantity(limits["memory"]) / MIB)] if "memory" in limits else []
            return result | {"metrics": {metric: value}}
        if (values := self.history(found.metadata.name, metric)) is not None:
            return result | {"metrics": {metric: values}}
        try:
            usage = self.custom.get_namespaced_custom_object(
                "metrics.k8s.io", "v1beta1", self.namespace, "pods", found.metadata.name
            )["containers"][0]["usage"]
        except (ApiException, IndexError, KeyError):
            return result | {"metrics": {metric: []}}
        if metric == "memory_mib":
            value = [round(parse_quantity(usage["memory"]) / MIB)]
        else:
            value = [round(parse_quantity(usage["cpu"]) * 1000)]
        return result | {"metrics": {metric: value}}
