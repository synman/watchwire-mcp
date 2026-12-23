"""One place for the Python names that differ between the mcp 1.x and mcp 2.x SDKs.

The wire format is the same on both SDKs: ``inputSchema``, ``readOnlyHint``, ``serverInfo``.
The Python attribute names moved to snake_case in 2.x, the server version and transport
settings moved, the HTTP client was renamed and ToolError moved module. The tests read these
names through this module so one suite runs on both SDKs. A helper that finds neither name
raises AttributeError naming both, so a further rename fails loudly instead of reading as
"not set".
"""
from importlib import import_module

try:
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:
    from mcp.server.fastmcp.exceptions import ToolError

__all__ = ["ToolError", "hint", "http_client", "schema", "server_version", "transport_security"]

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
