"""Where cluster facts come from: a made-up cluster in a file, or a real one.

CLUSTER_BACKEND chooses: `fixtures` (the default, for laptops, tests and the eval gate) or
`kubernetes` (on the server, see mcp_server/kubernetes_backend.py).
"""

import json
from pathlib import Path
from typing import Any, Literal, Protocol

from app.settings import get_settings

Metric = Literal["memory_mib", "memory_limit_mib", "cpu_millicores"]
FIXTURES = Path(__file__).parent.parent / "fixtures" / "cluster.json"


def resolve_pod(pod: str, names: list[str]) -> tuple[str | None, dict[str, Any] | None]:
    """The one pod a name means. An exact name wins. A prefix is used only when just one pod has it."""
    if pod in names:
        return pod, None
    matches = sorted(name for name in names if pod and name.startswith(pod))
    if len(matches) == 1:
        return matches[0], None
    if matches:
        return None, {"error": f"pod {pod!r} matches more than one pod", "known_pods": matches}
    return None, {"error": f"pod {pod!r} not found", "known_pods": sorted(names)}


class ClusterBackend(Protocol):
    name: str

    def pod_status(self, pod: str | None) -> dict[str, Any]: ...
    def pod_logs(self, pod: str, lines: int) -> dict[str, Any]: ...
    def metrics(self, pod: str, metric: Metric) -> dict[str, Any]: ...


def make_backend() -> "ClusterBackend":
    if get_settings().cluster_backend == "kubernetes":
        from mcp_server.kubernetes_backend import KubernetesBackend

        return KubernetesBackend(get_settings().cluster_namespace)
    return FixtureBackend()


class FixtureBackend:
    name = "fixtures"

    def __init__(self, path: Path = FIXTURES):
        self.pods: dict[str, dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))

    def _find(self, pod: str) -> tuple[str | None, dict[str, Any] | None]:
        """Exact name first, then a prefix when it matches one pod and not two."""
        return resolve_pod(pod, list(self.pods))

    def _read(self, pod: str, key: str) -> dict[str, Any]:
        name, error = self._find(pod)
        if error or name is None:
            return error or {"error": f"pod {pod!r} not found", "known_pods": sorted(self.pods)}
        return {"pod": name, key: self.pods[name][key]}

    def pod_status(self, pod: str | None) -> dict[str, Any]:
        if pod:
            return self._read(pod, "status")
        return {"pods": {name: data["status"]["state"] for name, data in self.pods.items()}}

    def pod_logs(self, pod: str, lines: int) -> dict[str, Any]:
        result = self._read(pod, "logs")
        if "logs" in result:
            result["logs"] = result["logs"][-max(1, lines) :]
        return result

    def metrics(self, pod: str, metric: Metric) -> dict[str, Any]:
        result = self._read(pod, "metrics")
        if "metrics" in result:
            result["metrics"] = {metric: result["metrics"][metric]}
        return result
