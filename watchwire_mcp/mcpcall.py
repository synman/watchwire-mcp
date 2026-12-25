"""Minimal streamable-HTTP MCP client: one read-only tools/call. No secret printed."""
import logging
import json, os, ssl, sys, threading, urllib.request

from watchwire_mcp.config import env, isaac_root, mcp_bearers, mcp_url, secret
from watchwire_mcp.wake import _NoRedirect

# Named in words: run as a program this module is "__main__", which is outside the package's logger.
log = logging.getLogger("watchwire_mcp.mcpcall")

CA = os.path.join(os.path.expanduser("~"), ".certs", "macos_bundle.pem")
CTX = ssl.create_default_context(cafile=CA) if os.path.exists(CA) else ssl.create_default_context()
_OPENER = urllib.request.build_opener(urllib.request.HTTPSHandler(context=CTX), _NoRedirect())


def _bearer():
    if env("NO_AUTH"):
        return {}
    token = (secret("ADMIN_TOKEN") or "").strip()
    if token:
        return {"Authorization": "Bearer " + token}
    sys.path.insert(0, os.path.join(isaac_root(), "security", "node-vault-mcp", "services"))
    from vault_secrets.core import get_secret_value
    from vault_secrets import settings
    name = getattr(settings, "get", lambda k, d=None: d)("default_entry", "bearer-token") or "bearer-token"
    tok = get_secret_value(name)
    return {"Authorization": "Bearer " + tok} if tok else {}


_CLIENTS = {}
# Guards _CLIENTS and Client._id. Never held across a network call: Client.__init__ calls _id.
_LOCK = threading.Lock()


class Client:
    def __init__(self, url=None, bearer=None):
        self.url = url or env("MCP_URL")
        if not self.url:
            raise RuntimeError("no MCP url: pass one or set WATCHWIRE_MCP_URL")
        self.sid = None
        self.auth = {"Authorization": "Bearer " + bearer} if bearer else _bearer()
        self.n = 0
        r = self._post({"jsonrpc": "2.0", "id": self._id(), "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                   "clientInfo": {"name": "watchwire", "version": "1"}}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect=False)

    def _id(self):
        with _LOCK:
            self.n += 1
            return self.n

    def _post(self, body, expect=True):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        h.update(self.auth)
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers=h, method="POST")
        with _OPENER.open(req, timeout=60) as r:
            self.sid = r.headers.get("Mcp-Session-Id") or self.sid
            raw = r.read().decode("utf-8", "replace")
        if not expect:
            return None
        if raw.lstrip().startswith("{"):
            return json.loads(raw)
        last = None
        for line in raw.splitlines():
            if line.startswith("data:"):
                last = json.loads(line[5:].strip())
        return last

    def list_tools(self, max_pages=20):
        """Every tool the server lists, following nextCursor for at most max_pages pages."""
        tools, cursor = [], None
        for _ in range(max_pages):
            params = {"cursor": cursor} if cursor else {}
            r = self._post({"jsonrpc": "2.0", "id": self._id(), "method": "tools/list", "params": params})
            if r is None or "error" in r:
                raise RuntimeError("mcp error: %s" % (r and r.get("error")))
            tools.extend(r["result"].get("tools", []))
            cursor = r["result"].get("nextCursor")
            if not cursor:
                return tools
        raise RuntimeError("tools/list ran past %d pages" % max_pages)

    def call(self, tool, args):
        r = self._post({"jsonrpc": "2.0", "id": self._id(), "method": "tools/call",
                        "params": {"name": tool, "arguments": args}})
        if r is None or "error" in r:
            raise RuntimeError("mcp error: %s" % (r and r.get("error")))
        res = r["result"]
        if res.get("isError"):
            raise RuntimeError("tool error: %s" % json.dumps(res)[:300])
        txt = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        try:
            out = json.loads(txt)
        except Exception as exc:
            log.debug("%s skipped %s", "call", type(exc).__name__)
            out = txt
        # FastMCP sends a list as one text block per item, so the joined text parses for one item only.
        # The whole list is in structuredContent, under its own wrapper key. When the text parses to that
        # same object, "result" is the tool's own key and not the wrapper.
        wrapped = res.get("structuredContent")
        if (isinstance(wrapped, dict) and set(wrapped) == {"result"} and isinstance(wrapped["result"], list)
                and out != wrapped):
            return wrapped["result"]
        if isinstance(out, dict) and isinstance(out.get("result"), str):
            try:
                return json.loads(out["result"])
            except Exception as exc:
                log.debug("%s skipped %s", "call", type(exc).__name__)
                return out
        return out


def client_for(mount):
    """The cached Client for one MCP mount: the address config.mcp_url gives, and the server's own bearer when
    config.mcp_bearers names one, else the admin bearer."""
    with _LOCK:
        cached = _CLIENTS.get(mount)
    if cached is not None:
        return cached
    url = mcp_url(mount)
    if not url:
        raise RuntimeError("no MCP base: set WATCHWIRE_MCP_BASE or WATCHWIRE_PUBLIC_HOST")
    made = Client(url, mcp_bearers().get(mount))
    with _LOCK:
        return _CLIENTS.setdefault(mount, made)


def forget(mount=None):
    """Drop one cached mount client, or all of them when mount is None."""
    with _LOCK:
        if mount is None:
            _CLIENTS.clear()
        else:
            _CLIENTS.pop(mount, None)


if __name__ == "__main__":
    c = Client()
    out = c.call(sys.argv[1], json.loads(sys.argv[2]))
    print(json.dumps(out)[:1500])
