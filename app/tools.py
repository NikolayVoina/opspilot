"""Client side of the MCP server: the tools the diagnostics agent is allowed to call."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Protocol

from mcp import Client

from app.settings import get_settings

ALLOWED_TOOLS = frozenset({"get_pod_status", "get_pod_logs", "query_metrics"})


class Toolbox(Protocol):
    async def specs(self) -> list[dict[str, Any]]: ...
    async def call(self, name: str, args: dict[str, Any]) -> str: ...


class McpToolbox:
    def __init__(self, client: Client):
        self.client = client

    async def specs(self) -> list[dict[str, Any]]:
        """Tool descriptions in the format the model expects."""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description or "",
                    "parameters": t.input_schema,
                },
            }
            for t in (await self.client.list_tools()).tools
        ]

    async def call(self, name: str, args: dict[str, Any]) -> str:
        result = await self.client.call_tool(name, args)
        text = "\n".join(c.text for c in result.content if c.type == "text")
        if result.is_error:
            raise RuntimeError(text)
        return text


@asynccontextmanager
async def mcp_toolbox(server: Any = None) -> AsyncIterator[Toolbox]:
    """Tools of the MCP service; tests pass a server object to connect in-process."""
    async with Client(server or get_settings().mcp_url) as client:
        yield McpToolbox(client)
