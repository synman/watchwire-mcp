"""Watch adapters: one module per source, imported as adapters.<source> by engine.load().

Contract. An adapter module defines:
  SOURCE    str, the source name a watch record carries (matches the module name).
  MOUNT     the MCP mount name the adapter reads through (for example "snow-mcp"), or None.
  MIN_POLL  int seconds, the shortest gap between two polls of one watch (the engine floors it at 60).
  snapshot(call, target) -> dict. Reads the watched record once through call(tool, args) and
            returns its state. The dict carries "closed": True when the record has ended.
  diff(old, new) -> list[str]. The events that changed between two snapshots, one string each.
  default_call(tool, args), only when MOUNT is None: the call the engine passes to snapshot.
"""


class SignInFailed(ValueError):
    """The server behind a source could not sign in, so the read says nothing about the record."""
