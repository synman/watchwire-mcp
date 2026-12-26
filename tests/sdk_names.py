"""One place for the Python names that differ between the mcp 1.x and mcp 2.x SDKs.

The wire format is the same on both SDKs: ``inputSchema``, ``readOnlyHint``, ``serverInfo``.
The Python attribute names moved to snake_case in 2.x, the server version and transport
settings moved, the HTTP client was renamed and ToolError moved module. The tests read these
names through this module so one suite runs on both SDKs. A helper that finds neither name
raises AttributeError naming both, so a further rename fails loudly instead of reading as
"not set".
"""
import inspect
from contextlib import asynccontextmanager
from importlib import import_module

try:
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:
    from mcp.server.fastmcp.exceptions import ToolError

__all__ = ["ToolError", "answers_without_session", "call_tool", "hint", "http_client", "is_error", "open_http",
           "schema", "server_version", "transport_security"]

_HINTS = {
    "read_only": ("read_only_hint", "readOnlyHint"),
    "destructive": ("destructive_hint", "destructiveHint"),
    "idempotent": ("idempotent_hint", "idempotentHint"),
    "open_world": ("open_world_hint", "openWorldHint"),
}


def _either(obj, new, old):
    if hasattr(obj, new):
        return new
    if hasattr(obj, old):
        return old
    raise AttributeError(f"{type(obj).__name__} has neither {new!r} nor {old!r}")


def schema(tool):
    """A tool's input JSON schema, the dict the tool holds."""
    return getattr(tool, _either(tool, "input_schema", "inputSchema"))


def hint(annotations, name):
    """A tool annotation hint by short name: read_only, destructive, idempotent or open_world."""
    if name not in _HINTS:
        raise ValueError(f"not a tool annotation hint: {name!r}")
    return getattr(annotations, _either(annotations, *_HINTS[name]))


def is_error(result):
    """Whether a tool call result is an error: isError on 1.x, is_error on 2.x."""
    return getattr(result, _either(result, "is_error", "isError"))


def server_version(mcp):
    """The server version: mcp._mcp_server.version on 1.x, mcp.version on 2.x."""
    if hasattr(mcp, "_mcp_server"):
        return mcp._mcp_server.version
    if hasattr(mcp, "version"):
        return mcp.version
    raise AttributeError(f"{type(mcp).__name__} has neither '_mcp_server' nor 'version'")


def transport_security(mcp):
    """Transport security: mcp.settings.transport_security on 1.x, mcp.transport_security on 2.x."""
    settings = getattr(mcp, "settings", None)
    if hasattr(settings, "transport_security"):
        return settings.transport_security
    if hasattr(mcp, "transport_security"):
        return mcp.transport_security
    raise AttributeError(f"{type(mcp).__name__} has neither 'settings.transport_security' nor 'transport_security'")


def http_client():
    """The streamable HTTP client callable: streamablehttp_client on 1.x, streamable_http_client on 2.x."""
    module = import_module("mcp.client.streamable_http")
    return getattr(module, _either(module, "streamablehttp_client", "streamable_http_client"))


@asynccontextmanager
async def open_http(url, headers):
    """The streamable HTTP client with request headers, on either SDK. Yields (read, write, None): 2.x has no
    session-id getter, so the third slot is None there."""
    client = http_client()
    if "headers" in inspect.signature(client).parameters:
        async with client(url, headers=headers) as (read, write, _):
            yield read, write, _
        return
    import httpx2

    # The SDK's own client limits. httpx2 alone gives 5 s to each read, which a loaded host can pass.
    limits = httpx2.Timeout(30, read=300)
    async with client(url, http_client=httpx2.AsyncClient(headers=headers, timeout=limits)) as (read, write):
        yield read, write, None


def call_tool(manager, name, args):
    """A ToolManager.call_tool coroutine: 2.x takes the request context as a third argument, 1.x does not."""
    if "context" in inspect.signature(manager.call_tool).parameters:
        return manager.call_tool(name, args, None)
    return manager.call_tool(name, args)


def answers_without_session(app, host):
    """Whether the app answers an initialize with no Mcp-Session-Id: the stateless behavior, asked of the
    app that build_http_app returned, on either SDK. Host must be one the app's transport security allows."""
    from starlette.testclient import TestClient

    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "sdk-names", "version": "1"}}}
    headers = {"Accept": "application/json, text/event-stream", "Host": host}
    with TestClient(app) as client:
        answer = client.post("/mcp", json=body, headers=headers)
    assert answer.status_code == 200, answer.text
    return "mcp-session-id" not in answer.headers
