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
from mcp_server.backend import Metric, resolve_pod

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
        """Exact name first. A prefix is used only when it matches one pod, never the first of many."""
        pods = self._pods()
        name, error = resolve_pod(pod, list(pods))
        if error or name is None:
            return None, error or {"error": f"pod {pod!r} not found", "known_pods": sorted(pods)}
        return pods[name], {"pod": name}

    def _statuses(self, pod: Any) -> list[Any]:
        return list(pod.status.container_statuses or [])

    def _specs(self, pod: Any) -> list[Any]:
        return list(pod.spec.containers or [])

    def _several(self, pod: Any) -> bool:
        return len(self._specs(pod)) > 1 or len(self._statuses(pod)) > 1

    def _facts(self, status: Any, name: str) -> dict[str, Any]:
        state, last = container_state(status)
        return {
            "name": name,
            "ready": bool(status and status.ready),
            "restarts": status.restart_count if status else 0,
            "state": state if status else "Pending",
            "last_exit_code": last.exit_code if last else None,
            "last_reason": last.reason if last else None,
        }

    def _state(self, pod: Any) -> str:
        statuses = self._statuses(pod)
        if self._several(pod):
            by_name = {status.name: status for status in statuses}
            parts = [
                f"{spec.name}: {self._facts(by_name.get(spec.name), spec.name)['state']}"
                for spec in self._specs(pod)
            ]
            return ", ".join(parts)
        if statuses:
            return container_state(statuses[0])[0]
        return str(pod.status.phase or "Pending")

    def pod_status(self, pod: str | None) -> dict[str, Any]:
        if not pod:
            return {"pods": {name: self._state(p) for name, p in self._pods().items()}}
        found, result = self._find(pod)
        if found is None:
            return result
        selector = f"involvedObject.name={found.metadata.name}"
        events = self.core.list_namespaced_event(self.namespace, field_selector=selector).items
        events.sort(key=lambda e: e.last_timestamp or e.event_time or e.metadata.creation_timestamp)
        seen = [e.message for e in events[-5:]]
        if self._several(found):
            by_name = {status.name: status for status in self._statuses(found)}
            return result | {
                "status": {
                    "namespace": self.namespace,
                    "phase": found.status.phase,
                    "events": seen,
                    "containers": [
                        self._facts(by_name.get(spec.name), spec.name)
                        for spec in self._specs(found)
                    ],
                }
            }
        statuses = self._statuses(found)
        status = statuses[0] if statuses else None
        facts = self._facts(status, getattr(status, "name", "") or "")
        return result | {
            "status": {
                "namespace": self.namespace,
                "phase": found.status.phase,
                "ready": facts["ready"],
                "restarts": facts["restarts"],
                "state": facts["state"] if status else found.status.phase,
                "last_exit_code": facts["last_exit_code"],
                "last_reason": facts["last_reason"],
                "events": seen,
            }
        }

    def pod_logs(self, pod: str, lines: int) -> dict[str, Any]:
        found, result = self._find(pod)
        if found is None:
            return result
        name, lines = found.metadata.name, max(1, lines)
        if self._several(found):
            by_name = {status.name: status for status in self._statuses(found)}
            logs = {
                spec.name: self._log(name, spec.name, lines, by_name.get(spec.name))
                for spec in self._specs(found)
            }
            return result | {"logs": logs}
        statuses = self._statuses(found)
        status = statuses[0] if statuses else None
        return result | {"logs": self._log(name, None, lines, status)}

    def _log(self, pod: str, container: str | None, lines: int, status: Any) -> list[str]:
        restarted = bool(status and status.restart_count)
        text = ""
        # A crashed container's own words are in its previous run.
        for previous in (False, True) if restarted else (False,):
            try:
                text = self.core.read_namespaced_pod_log(
                    pod,
                    self.namespace,
                    tail_lines=lines,
                    previous=previous,
                    **({"container": container} if container else {}),
                )
            except ApiException as e:
                if e.status != 400:  # 400: the container has not started yet
                    raise
            if str(text).strip():
                break
        return str(text).splitlines()[-lines:]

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
            return result | self._memory_limit(found, metric)
        if (values := self.history(found.metadata.name, metric)) is not None:
            return result | {"metrics": {metric: values}}
        try:
            usage = self.custom.get_namespaced_custom_object(
                "metrics.k8s.io", "v1beta1", self.namespace, "pods", found.metadata.name
            )["containers"]
        except (ApiException, KeyError):
            return result | {"metrics": {metric: []}}
        return result | self._usage(usage, metric)

    def _memory_limit(self, found: Any, metric: Metric) -> dict[str, Any]:
        """Every container's limit. One container stays a single number; several are not the first."""
        per: dict[str, int] = {}
        for spec in self._specs(found):
            limits = getattr(spec.resources, "limits", None) or {}
            if "memory" in limits:
                per[getattr(spec, "name", "") or "container"] = round(
                    parse_quantity(limits["memory"]) / MIB
                )
        if not per:
            return {"metrics": {metric: []}}
        body: dict[str, Any] = {"metrics": {metric: [sum(per.values())]}}
        if len(per) > 1:
            body["containers"] = {name: [value] for name, value in per.items()}
        return body

    def _usage(self, containers: list[dict[str, Any]], metric: Metric) -> dict[str, Any]:
        """Current usage of every container. Several containers are summed, not taken from the first."""
        per: dict[str, int] = {}
        for container in containers:
            usage = container["usage"]
            if metric == "memory_mib":
                value = round(parse_quantity(usage["memory"]) / MIB)
            else:
                value = round(parse_quantity(usage["cpu"]) * 1000)
            per[container.get("name", "")] = value
        if not per:
            return {"metrics": {metric: []}}
        body: dict[str, Any] = {"metrics": {metric: [sum(per.values())]}}
        if len(per) > 1:
            body["containers"] = {name: [value] for name, value in per.items()}
        return body
