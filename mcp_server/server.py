"""python -m mcp_server.server: read-only on-call tools over MCP (stateless Streamable HTTP)."""

from typing import Any

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from app import logs
from app.settings import get_settings
from mcp_server.backend import ClusterBackend, Metric, make_backend

READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
PORT = 8001

mcp = MCPServer("opspilot", log_level="WARNING")
# After MCPServer, which sets up plain-text logging of its own.
logs.setup("opspilot-mcp")
cluster: ClusterBackend = make_backend()


@mcp.tool(annotations=READ_ONLY)
def search_runbooks(question: str) -> dict[str, Any]:
    """Search the on-call runbooks and return the most relevant sections."""
    # Imported here because the embedding model is slow to load and other tools do not need it.
    from app.rag import retrieve

    return {"sections": [vars(c) for c in retrieve(question)]}


@mcp.tool(annotations=READ_ONLY)
def get_pod_status(pod: str | None = None) -> dict[str, Any]:
    """Status, restarts, last exit code and events of one pod. Without a pod, list all pods."""
    return {"source": cluster.name, **cluster.pod_status(pod)}


@mcp.tool(annotations=READ_ONLY)
def get_pod_logs(pod: str, lines: int = 50) -> dict[str, Any]:
    """Last log lines of a pod."""
    return {"source": cluster.name, **cluster.pod_logs(pod, lines)}


@mcp.tool(annotations=READ_ONLY)
def query_metrics(pod: str, metric: Metric) -> dict[str, Any]:
    """Recent values of one metric of a pod, oldest first."""
    return {"source": cluster.name, **cluster.metrics(pod, metric)}


if __name__ == "__main__":
    mcp.run(
        "streamable-http",
        host=get_settings().mcp_host,
        port=PORT,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[f"mcp:{PORT}", f"localhost:{PORT}", f"127.0.0.1:{PORT}"]
        ),
    )
