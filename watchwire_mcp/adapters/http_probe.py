"""HTTP probe watch adapter: whether one url's answer satisfies a predicate, read by one GET per poll.

Pure functions only. The engine owns the cursor. A failed GET is state (reachable false), never an
exception, so the engine's three-failure stop never fires for it. Stdlib only; the probe never
follows a redirect, and the basic auth value never reaches an exception text or a log line.
"""

import logging
import base64
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from watchwire_mcp import config
from watchwire_mcp.checks import bounded_search, regex_too_complex
from watchwire_mcp.mcpcall import CTX

log = logging.getLogger(__name__)

SOURCE = "http_probe"
MOUNT = None
MIN_POLL = 60
MAX_INTERVAL = 86400
TIMEOUT = 5
MAX_BODY = 1048576
OPS = ("eq", "ne", "lt", "gt", "matches")

_URL_TEXT = "probe url must be http or https with a host and no userinfo"


class Unreachable(Exception):
    """The url gave no 2xx answer: a refused connection, a timeout, a non-2xx, or a redirect."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect, so the probe never follows one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _default_opener():
    # CTX trusts the site CA bundle the MCP client uses, so a probe can read a host behind a private CA.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=CTX), _NoRedirect())


def _host(url):
    """The lower-case host of an http or https url with no userinfo. Raises ValueError otherwise."""
    if not isinstance(url, str):
        raise ValueError(_URL_TEXT)
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
    except ValueError:
        raise ValueError(_URL_TEXT) from None
    if parts.scheme not in ("http", "https") or not host or "@" in parts.netloc:
        raise ValueError(_URL_TEXT)
    return host.lower()


def _allowed(host):
    if host not in config.probe_hosts():
        raise ValueError("probe host not allowed: %s" % host)


def _basic_auth_allowed(url):
    """Basic auth goes only over https, and only to the one configured auth host."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise ValueError("probe basic auth needs https")
    if parts.port not in (None, 443):
        raise ValueError("probe basic auth is not for this host")
    auth_host = config.probe_auth_host()
    if auth_host is None or auth_host != _host(url):
        raise ValueError("probe basic auth is not for this host")


def _regex(text):
    try:
        return re.compile(text)
    except (re.error, TypeError) as exc:
        log.debug("%s skipped %s", "_regex", type(exc).__name__)
        return None


def _field(target, key):
    """A required target key's value, or None when the key is absent, so validate refuses it."""
    return target[key] if key in target else None


def validate(target):
    _allowed(_host(_field(target, "url")))
    has_json, has_pattern = "json_path" in target, "pattern" in target
    if has_json == has_pattern:
        raise ValueError("probe target needs exactly one of json_path or pattern")
    if has_json:
        path = target.get("json_path")
        if not isinstance(path, str) or not path:
            raise ValueError("probe json_path must be a non-empty string")
    else:
        pattern = target.get("pattern")
        if not isinstance(pattern, str) or _regex(pattern) is None:
            raise ValueError("probe pattern does not compile")
        if regex_too_complex(pattern):
            raise ValueError("probe pattern is too complex")
    when = _field(target, "when")
    if not isinstance(when, dict) or set(when) != {"op", "value"}:
        raise ValueError("probe when must be an object with op and value")
    if when["op"] not in OPS:
        raise ValueError("probe op must be eq, ne, lt, gt or matches")
    if when["op"] == "matches" and (not isinstance(when["value"], str)
                                    or _regex(when["value"]) is None):
        raise ValueError("probe when value does not compile")
    if when["op"] == "matches" and regex_too_complex(when["value"]):
        raise ValueError("probe when value is too complex")
    if "auth" in target:
        if target["auth"] != "basic":
            raise ValueError("probe auth must be basic")
        if config.probe_basic_auth() is None:
            raise ValueError("probe basic auth unavailable")
        _basic_auth_allowed(_field(target, "url"))
    interval = target.get("interval", MIN_POLL)
    if isinstance(interval, bool) or not isinstance(interval, int) or not MIN_POLL <= interval <= MAX_INTERVAL:
        raise ValueError("probe interval must be an integer %d to %d seconds" % (MIN_POLL, MAX_INTERVAL))


def poll_gap(target):
    """Seconds between polls of this target: its interval, else the shortest one."""
    return target.get("interval", MIN_POLL)


def default_call(tool, args, opener=None):
    if tool != "get":
        raise ValueError("probe tool must be get")
    url = args["url"]
    _allowed(_host(url))
    headers = {}
    if args.get("auth") == "basic":
        credential = config.probe_basic_auth()
        if credential is None:
            raise ValueError("probe basic auth unavailable")
        _basic_auth_allowed(url)
        headers["Authorization"] = "Basic " + base64.b64encode(
            credential.encode("utf-8")).decode("ascii")
    request = urllib.request.Request(url, headers=headers)
    opener = opener if opener is not None else _default_opener()
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            status = response.getcode()
            body = response.read(MAX_BODY).decode("utf-8", errors="replace")
    except (urllib.error.HTTPError, OSError, http.client.HTTPException):
        raise Unreachable() from None
    if not 200 <= status < 300:
        raise Unreachable()
    return {"status": status, "body": body}


def extract(body, target):
    path = target.get("json_path")
    if path is not None:
        try:
            node = json.loads(body)
        except ValueError as exc:
            log.debug("%s skipped %s", "extract", type(exc).__name__)
            return None
        for seg in path.split("."):
            if isinstance(node, list):
                if not re.fullmatch(r"[0-9]+", seg) or int(seg) >= len(node):
                    return None
                node = node[int(seg)]
            elif isinstance(node, dict):
                if seg not in node:
                    return None
                node = node[seg]
            else:
                return None
        return node
    matched, value = bounded_search(target.get("pattern"), body)
    return value if matched else None


def _normal(value):
    """One form for both sides of a predicate: a bool is "true" or "false", a number stays a number,
    anything else is str."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return value
    return str(value)


def holds(value, when):
    if value is None:
        return False
    value, want, op = _normal(value), _normal(when["value"]), when["op"]
    if op in ("eq", "ne"):
        numeric = isinstance(value, (int, float)) and isinstance(want, (int, float))
        same = value == want if numeric else str(value) == str(want)
        return same if op == "eq" else not same
    if op in ("lt", "gt"):
        try:
            left, right = float(value), float(want)
        except (TypeError, ValueError) as exc:
            log.debug("%s skipped %s", "holds", type(exc).__name__)
            return False
        return left < right if op == "lt" else left > right
    return bounded_search(want, str(value))[0]


def snapshot(call, target):
    validate(target)
    url = target["url"]
    when = target["when"]
    pred = "%s %s" % (when["op"], _normal(when["value"]))
    try:
        answer = call("get", {"url": url, "auth": target.get("auth")})
    except Unreachable as exc:
        log.debug("%s failed %s", "snapshot", type(exc).__name__)
        return {"ref": url, "reachable": False, "holds": None, "value": None, "pred": pred,
                "closed": False}
    value = extract(answer["body"], target)
    text = None if value is None else str(value)[:64]
    return {"ref": url, "reachable": True, "holds": holds(value, when), "value": text,
            "pred": pred, "closed": False}


def advance(old, new):
    """The cursor the engine saves. It holds no value, so a value that changes every poll writes
    nothing; while the url is unreachable, the last holds carries."""
    if new["reachable"]:
        return dict(new, value=None)
    return dict(new, holds=old["holds"], value=None)


def diff(old, new):
    url = new["ref"]
    if old["reachable"] and not new["reachable"]:
        return ["%s unreachable" % url]
    lines = []
    if not old["reachable"] and new["reachable"]:
        lines.append("%s reachable again" % url)
    if new["reachable"] and old["holds"] is not None and new["holds"] != old["holds"]:
        if new["holds"]:
            lines.append("%s now %s (value %s)" % (url, new["pred"], new["value"]))
        else:
            lines.append("%s no longer %s" % (url, new["pred"]))
    return lines
