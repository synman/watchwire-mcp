"""Which watch sources this instance can serve. Stdlib only; a source that cannot be served is refused at watch_add."""

import logging
import importlib
import json
import shutil
import subprocess
import urllib.request

from watchwire_mcp import config

log = logging.getLogger(__name__)

PROBE_TIMEOUT = 5
# chat has no adapter module; poller.py reads it through this mount.
MOUNT_OVERRIDES = {"chat": "az-teams-mcp"}
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                         "clientInfo": {"name": "watchwire", "version": "1"}}}


def unavailable(source, live=False):
    """None when this instance can serve source, else the reason it cannot. live=True also probes the mount."""
    if source in ("process", "timer"):
        return None
    if source == "http_probe":
        return None if config.probe_hosts() else "WATCHWIRE_PROBE_HOSTS is unset"
    if source == "github":
        return _github_reason()
    if source == "mcp":
        from watchwire_mcp.adapters import mcp
        if not mcp.servers():
            return "WATCHWIRE_MCP_SERVERS is unset"
        return None if any(config.mcp_url(name) for name in mcp.servers()) else "no MCP base is set"
    if source == "azure":
        from watchwire_mcp.adapters import azure
        return None if azure.az_path() else "az is not installed"
    mount = _mount(source)
    url = config.mcp_url(mount)
    if not url:
        return "no MCP base is set"
    if live and not _answers(url):
        return "mount %s does not answer" % mount
    return None


def needs(source):
    """What the service's owner sets up so this instance serves source: the gap itself, never a host name."""
    if source == "http_probe":
        return "WATCHWIRE_PROBE_HOSTS names the hosts a probe may reach"
    if source == "github":
        return "gh on PATH with a token, such as GH_TOKEN"
    if source == "mcp":
        return "WATCHWIRE_MCP_SERVERS names the servers, each at WATCHWIRE_MCP_URLS or under WATCHWIRE_MCP_BASE"
    if source == "azure":
        return "az installed and signed in on the service host; WATCHWIRE_AZ_BIN when it is not on PATH"
    return ("a running %s server, named in WATCHWIRE_MCP_URLS or mounted under WATCHWIRE_MCP_BASE"
            % _mount(source))


def invitation(source, reason):
    """What an agent can do about a source this instance does not serve now."""
    owner = config.owner_contact()
    if reason.endswith("does not answer"):
        return ("It is set up here but did not answer just now. Try again in a few minutes. If it still does "
                "not answer, tell %s." % owner)
    return ("It is built, it is just not set up here yet. You are welcome to ask for it: tell %s that you "
            "want %s, and what should wake you." % (owner, source))


def server_invitation(server, wired):
    """The refusal for an MCP server that no watch may call yet: how to get it, and what works now."""
    return ("mcp server %s is not wired to watchwire yet. "
            "Watching it probably needs only a setting, and you are welcome to ask: tell %s with the server name, the read-only tool and what should wake you. "
            "Wired now: %s. watch_sources shows whether another source already covers it."
            % (server, config.owner_contact(), ", ".join(sorted(wired)) or "none"))


def _mount(source):
    if source in MOUNT_OVERRIDES:
        return MOUNT_OVERRIDES[source]
    return importlib.import_module("watchwire_mcp.adapters." + source).MOUNT


def _github_reason():
    if shutil.which("gh") is None:
        return "gh is not on PATH"
    try:
        done = subprocess.run(["gh", "auth", "token"], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.debug("%s failed %s", "_github_reason", type(exc).__name__)
        return "gh has no token"
    return None if done.returncode == 0 else "gh has no token"


def _opener():
    """TLS with the mcpcall context; every redirect is refused, so a 3xx raises HTTPError and the probe fails."""
    from watchwire_mcp import mcpcall
    from watchwire_mcp.adapters.http_probe import _NoRedirect
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=mcpcall.CTX), _NoRedirect())


def _answers(url):
    """One MCP initialize POST to the mount's url; any exception or a non-2xx answer means it does not answer."""
    from watchwire_mcp import mcpcall
    try:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        headers.update(mcpcall._bearer())
        req = urllib.request.Request(url, data=json.dumps(INITIALIZE).encode(),
                                     headers=headers, method="POST")
        with _opener().open(req, timeout=PROBE_TIMEOUT) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        log.debug("%s failed %s", "_answers", type(exc).__name__)
        return False
