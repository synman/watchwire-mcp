"""The one place watchwire_mcp touches mcp SDK names. Everything else imports from here.

mcp 1.x: FastMCP in mcp.server.fastmcp, transport security on the server's settings. mcp 2.x: MCPServer
in mcp.server.mcpserver, transport security on the server, ToolError in mcp.server.mcpserver.exceptions.
"""
import functools
import inspect
import logging
import os
import sys

import mcp as _sdk_package

try:
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
    SDK_MAJOR = 2
except ImportError:
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError
    SDK_MAJOR = 1

__all__ = ["MCP_PATH", "SDK_MAJOR", "ToolError", "bind_transport_security", "http_app", "make_server",
           "refusing", "registered_tools", "skills_served"]

MCP_PATH = "/mcp"
_TRANSLATED = (ValueError, PermissionError, KeyError)


def skills_extension():
    """(Skills class, None) when the MCP skills extension imports, else (None, why it does not). Imports at call time."""
    if SDK_MAJOR == 1:
        return None, "mcp 1.x has no skills extension"
    try:
        from mcp.extensions.skills.server import Skills
    except ImportError as exc:
        return None, str(exc) or type(exc).__name__
    return Skills, None


def skills_served():
    """Whether make_server serves the skills folder on this interpreter."""
    return skills_extension()[0] is not None


class _CrashTextDropper(logging.Filter):
    """Keeps the SDK's line that a tool crashed and drops the traceback, which holds the exception's own text."""

    def filter(self, record):
        if record.exc_info or record.exc_text or record.stack_info:
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


_CRASH_TEXT_DROPPER = _CrashTextDropper()
_SDK_DIR = os.path.dirname(os.path.abspath(_sdk_package.__file__)) + os.sep


class _RootLibraryText(logging.Filter):
    """Withholds the text of a record made by a file of the SDK. On 1.x those hold a rejected request."""

    def filter(self, record):
        if os.path.abspath(record.pathname).startswith(_SDK_DIR):
            raised = record.exc_info[0].__name__ if isinstance(record.exc_info, tuple) and record.exc_info[0] else "none"
            record.msg = "mcp library line withheld file=%s line=%d exception=%s" % (
                os.path.basename(record.pathname), record.lineno, raised)
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


_ROOT_LIBRARY_TEXT = _RootLibraryText()
_factory_set = False


def _withhold_sdk_text_everywhere():
    """mcp 1.x: every record made by a file of the SDK, on any logger, is logged with its text withheld.

    Its loggers write caller text at WARNING and ERROR: a request it could not read, a tool name it does not know.
    """
    global _factory_set
    if _factory_set:
        return
    make = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = make(*args, **kwargs)
        _ROOT_LIBRARY_TEXT.filter(record)
        return record

    logging.setLogRecordFactory(factory)
    _factory_set = True


def make_server(name, instructions, version, skills_dir):
    """A server named name, with its version set on either SDK, serving skills_dir when the skills extension imports.

    When it does not, one line on stderr says why and the server starts without skills.
    """
    skills, why = skills_extension()
    if skills is None:
        sys.stderr.write("watchwire-mcp: skills are not served: %s\n" % why)
    if SDK_MAJOR == 2:
        sdk_log = logging.getLogger("mcp.server.mcpserver.server")
        sdk_log.setLevel(logging.WARNING)
        if _CRASH_TEXT_DROPPER not in sdk_log.filters:
            sdk_log.addFilter(_CRASH_TEXT_DROPPER)
        extensions = [skills(skills_dir)] if skills is not None else []
        return _Server(name, instructions=instructions, version=version, subscriptions=False, extensions=extensions)
    _withhold_sdk_text_everywhere()
    mcp = _Server(name, instructions=instructions, stateless_http=True)
    mcp._mcp_server.version = version
    return mcp


def bind_transport_security(mcp, security):
    """Keep the transport security object on the server: mcp.settings on 1.x, mcp.transport_security on 2.x."""
    if SDK_MAJOR == 2:
        mcp.transport_security = security
    else:
        mcp.settings.transport_security = security


def registered_tools(mcp):
    """The server's tool registry, tool name to tool. Raises AttributeError if the SDK stops keeping it there."""
    return mcp._tool_manager._tools


def http_app(mcp, transport_security):
    """The stateless streamable HTTP Starlette app at /mcp, with the given transport security."""
    bind_transport_security(mcp, transport_security)
    if SDK_MAJOR == 2:
        return mcp.streamable_http_app(streamable_http_path=MCP_PATH, stateless_http=True,
                                       transport_security=transport_security)
    return mcp.streamable_http_app()


def _refusal(exc):
    text = str(exc.args[0]) if len(exc.args) == 1 else str(exc)
    return ToolError(text)


def refusing(fn):
    """fn, with its ValueError, PermissionError and KeyError turned into a ToolError carrying the same text.

    Sync and async functions both work. The wrapper keeps fn's name, docstring and signature, and its
    __wrapped__ is the innermost function, so introspection reads the same tool as before.
    """
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def guarded(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except _TRANSLATED as exc:
                raise _refusal(exc) from exc
    else:
        @functools.wraps(fn)
        def guarded(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except _TRANSLATED as exc:
                raise _refusal(exc) from exc
    guarded.__wrapped__ = inspect.unwrap(fn)
    return guarded
