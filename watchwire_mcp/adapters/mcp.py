"""mcp watch adapter: call one read-only tool on an allowed MCP server and test a predicate on its answer.

The watch holds the call: the server, the tool, its arguments, what to pick out of the answer, the
predicate and the interval. The server must be a mount named in WATCHWIRE_MCP_SERVERS, and before
every call the server's own tool list must mark the tool readOnlyHint true, so a watch can never
run a tool that writes. A poll never waits for the call: snapshot() answers from the last finished
run and starts the next run on a background thread, the same way the azure source does. A failed
run keeps the last good answer and is never read as a change; three failed runs in a row are
reported once. A 429 stops the watch and is never retried.
"""

import logging
import hashlib
import json
import re
import threading
import time

from watchwire_mcp import config
from watchwire_mcp.adapters import azure
from watchwire_mcp.engine import HTTP_429_TEXT

log = logging.getLogger(__name__)

SOURCE = "mcp"
MOUNT = None
MIN_POLL = 60
MIN_INTERVAL = 300
DEFAULT_INTERVAL = 3600
MAX_INTERVAL = 86400
FAILING_AFTER = 3
KINDS = azure.KINDS
TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
LOG_TOOL_NAME = re.compile(r"[A-Za-z0-9._:-]{1,64}")
MAX_ARGUMENT_CHARS = 4000
MAX_SELECT_CHARS = 120
MAX_VALUES = 1000
MAX_STARTS_WITH = 10
MAX_START_CHARS = 40
# An argument named for one of these could carry a credential. A watch target is stored and
# listed, so it may hold none.
SECRET_WORDS = ("token", "secret", "password", "credential", "apikey", "api_key", "bearer",
                "cookie", "authorization", "passwd", "pwd")
# select grammar: dot-separated parts; each part is a key, then any number of [*] or [n].
SELECT_PART = re.compile(r"([A-Za-z0-9_-]*)((?:\[\*\]|\[\d{1,4}\])*)")
SELECT_STEP = re.compile(r"\[(\*|\d+)\]")
# The azure source's syntax-tree walker for expr predicates. It walks a checked tree; it runs no code.
_walk_tree = azure._eval

_LOCK = threading.Lock()
_STATE = {}


class Throttled(RuntimeError):
    """The server answered with a rate limit. The engine stops the watch and never retries it."""


def servers():
    """The mount names a watch may call, from WATCHWIRE_MCP_SERVERS. Unset or blank allows none."""
    items = (name.strip() for name in (config.env("MCP_SERVERS") or "").split(","))
    return frozenset(name for name in items if name)


def interval_of(target):
    return target.get("interval", DEFAULT_INTERVAL)


def _keys(value):
    """Every dict key anywhere in value."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


def parse_select(text):
    """The steps of a select path: a key name, "*" for every item of a list, or an int index.
    Raises ValueError unless text is dot-separated parts such as rows[*].status_set[*]."""
    if not isinstance(text, str) or not text or len(text) > MAX_SELECT_CHARS:
        raise ValueError("mcp select must be 1 to %d characters" % MAX_SELECT_CHARS)
    steps = []
    for part in text.split("."):
        match = SELECT_PART.fullmatch(part)
        if not match or not part:
            raise ValueError("mcp select must be keys and [*] or [n], joined by dots: %s" % part[:40])
        if match.group(1):
            steps.append(match.group(1))
        for step in SELECT_STEP.findall(match.group(2)):
            steps.append("*" if step == "*" else int(step))
    return steps


def pick(value, steps):
    """The values a select path finds in value, as a list. A key or index that is absent finds nothing."""
    found = [value]
    for step in steps:
        out = []
        for item in found:
            if step == "*":
                if isinstance(item, list):
                    out.extend(item)
            elif isinstance(step, int):
                if isinstance(item, list) and step < len(item):
                    out.append(item[step])
            elif isinstance(item, dict) and step in item:
                out.append(item[step])
        if len(out) > MAX_VALUES:
            raise RuntimeError("mcp select found over %d values; narrow it" % MAX_VALUES)
        found = out
    return found


def _parse_expr(text):
    """The azure source's checked expr parser, with one name, a, for the picked answer."""
    try:
        return azure.parse_expr(text, 1)
    except ValueError as exc:
        raise ValueError(str(exc).replace("azure expr", "mcp expr", 1)) from None


def _check_predicate(predicate):
    if not isinstance(predicate, dict) or predicate.get("kind") not in KINDS:
        raise ValueError("mcp predicate kind must be appears, disappears, changes, above, below or expr")
    kind = predicate["kind"]
    if kind in ("above", "below"):
        value = predicate.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("mcp predicate value must be a number for above and below")
        if set(predicate) != {"kind", "value"}:
            raise ValueError("mcp predicate takes only kind and value")
    elif kind == "expr":
        if set(predicate) != {"kind", "when"}:
            raise ValueError("mcp predicate expr takes only kind and when")
        _parse_expr(predicate["when"])
    elif set(predicate) != {"kind"}:
        raise ValueError("mcp predicate %s takes only kind" % kind)


def validate(target):
    """Raise ValueError unless target is a call this instance may make. It does not ask the server;
    check_read_only does that."""
    server = target["server"]
    allowed = servers()
    if not isinstance(server, str) or not TOOL_NAME.fullmatch(server):
        raise ValueError("mcp server must be a server name, not an address. Wired now: %s"
                         % (", ".join(sorted(allowed)) or "none"))
    if server not in allowed:
        from watchwire_mcp.availability import server_invitation
        raise ValueError(server_invitation(server, allowed))
    tool = target["tool"]
    if not isinstance(tool, str) or not TOOL_NAME.fullmatch(tool):
        raise ValueError("mcp tool must be 1 to 64 characters of letters, digits, _ . -")
    arguments = target.get("arguments", {})
    if not isinstance(arguments, dict):
        raise ValueError("mcp arguments must be a JSON object")
    if len(json.dumps(arguments)) > MAX_ARGUMENT_CHARS:
        raise ValueError("mcp arguments must be at most %d characters as JSON" % MAX_ARGUMENT_CHARS)
    for key in _keys(arguments):
        if any(word in key.lower().replace("-", "_") for word in SECRET_WORDS):
            raise ValueError("mcp arguments may not carry a credential: %s" % key[:40])
    if target.get("select") is not None:
        parse_select(target.get("select"))
    starts = target.get("starts_with")
    if starts is not None:
        if (not isinstance(starts, list) or not 1 <= len(starts) <= MAX_STARTS_WITH
                or not all(isinstance(s, str) and s and len(s) <= MAX_START_CHARS for s in starts)):
            raise ValueError("mcp starts_with must be a list of 1 to %d strings of 1 to %d characters"
                             % (MAX_STARTS_WITH, MAX_START_CHARS))
    _check_predicate(target["predicate"])
    interval = interval_of(target)
    if isinstance(interval, bool) or not isinstance(interval, int) or not (
            MIN_INTERVAL <= interval <= MAX_INTERVAL):
        raise ValueError("mcp interval must be an integer %d to %d seconds" % (MIN_INTERVAL, MAX_INTERVAL))


def check_read_only(call, target):
    """Raise ValueError unless the server lists the tool with readOnlyHint true."""
    for tool in call("tools/list", {"server": target["server"]}):
        if isinstance(tool, dict) and tool.get("name") == target["tool"]:
            if (tool.get("annotations") or {}).get("readOnlyHint") is True:
                return
            raise ValueError("mcp tool %s is not marked readOnlyHint true on %s"
                             % (target["tool"], target["server"]))
    raise ValueError("mcp tool %s is not listed on %s" % (target["tool"], target["server"]))


def default_call(tool, args):
    """tools/list or tools/call on one allowed server, through the cached client for its mount.
    Raises Throttled on a rate limit."""
    from watchwire_mcp.mcpcall import client_for, forget
    server = args["server"]
    if server not in servers():
        raise ValueError("mcp server is not allowed: %s" % server)
    if tool not in ("tools/list", "tools/call"):
        raise ValueError("mcp call must be tools/list or tools/call")
    try:
        client = client_for(server)
        if tool == "tools/list":
            return client.list_tools()
        return client.call(args["tool"], args["arguments"])
    except Exception as exc:
        forget(server)
        if getattr(exc, "code", None) == 429 or HTTP_429_TEXT.search(str(exc)):
            raise Throttled("status 429 from %s" % server) from None
        raise


def _answer(target, value):
    """The picked answer: the whole value, or what select finds, kept only where starts_with holds."""
    select, starts = target.get("select"), target.get("starts_with")
    if select is None and starts is None:
        return value
    if select is not None:
        values = pick(value, parse_select(select))
    else:
        values = value if isinstance(value, list) else [value]
    if starts is not None:
        values = [v for v in values if any(str(v).startswith(s) for s in starts)]
    return values


def _empty(value):
    return value is None or value == "" or value == [] or value == {}


def evaluate(value, predicate):
    """(holds, digest, shown) for one finished run's picked answer."""
    digest = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]
    shown = (value if isinstance(value, str) else json.dumps(value, sort_keys=True))[:64]
    kind = predicate["kind"]
    if kind == "changes":
        return None, digest, shown
    if kind in ("appears", "disappears"):
        present = not _empty(value)
        return (present if kind == "appears" else not present), digest, shown
    single = value[0] if isinstance(value, list) and len(value) == 1 else value
    if kind == "expr":
        if isinstance(single, bool) or not isinstance(single, (int, float, str)):
            raise RuntimeError("mcp value is not a number or a string; narrow it with select")
        try:
            holds = _walk_tree(_parse_expr(predicate["when"]).body, {"a": single})
        except RuntimeError as exc:
            raise RuntimeError(str(exc).replace("azure expr", "mcp expr", 1)) from None
        return bool(holds), digest, shown
    if isinstance(single, bool) or not isinstance(single, (int, float)):
        raise RuntimeError("mcp value is not a number; narrow it with select")
    holds = single > predicate["value"] if kind == "above" else single < predicate["value"]
    return holds, digest, shown


def _key(target):
    return json.dumps({"server": target["server"], "tool": target["tool"],
                       "arguments": target.get("arguments", {}), "select": target.get("select"),
                       "starts_with": target.get("starts_with"), "predicate": target["predicate"]},
                      sort_keys=True)


def _name(target):
    return "%s/%s" % (target["server"], target["tool"])


def _refresh(key, call, target):
    """Run the call once and store the outcome. Logs the call name, outcome and duration only: the
    answer and the error text never reach the log."""
    started = time.monotonic()
    try:
        check_read_only(call, target)
        value = call("tools/call", {"server": target["server"], "tool": target["tool"],
                                    "arguments": target.get("arguments", {})})
        result = dict(zip(("holds", "digest", "value"),
                          evaluate(_answer(target, value), target["predicate"])))
        update = {"result": result, "fails": 0, "error": None}
    except Throttled as exc:
        log.debug("%s failed %s", "_refresh", type(exc).__name__)
        update = {"throttled": str(exc)}
    except Exception as exc:
        log.debug("%s failed %s", "_refresh", type(exc).__name__)
        update = None
        error = str(exc)[:200] or type(exc).__name__
        kind = type(exc).__name__
    ms = int((time.monotonic() - started) * 1000)
    tool = target["tool"]
    if not (isinstance(tool, str) and LOG_TOOL_NAME.fullmatch(tool)):
        tool = "<invalid>"
    with _LOCK:
        state = _STATE[key]
        if update is None:
            state["fails"] = state.get("fails", 0) + 1
            state["error"] = error
        else:
            state.update(update)
        state["running"] = False
        fails = state.get("fails", 0)
    if update is None:
        log.warning("mcp call failed server=%s tool=%s error=%s fails=%d ms=%d",
                    target["server"], tool, kind, fails, ms)
    elif "throttled" in update:
        log.warning("mcp call throttled server=%s tool=%s ms=%d", target["server"], tool, ms)
    else:
        log.info("mcp call ok server=%s tool=%s holds=%s ms=%d", target["server"], tool, result["holds"], ms)


def _pred_text(predicate):
    if predicate["kind"] in ("above", "below"):
        return "%s %s" % (predicate["kind"], predicate["value"])
    if predicate["kind"] == "expr":
        return "expr %s" % " ".join(predicate["when"].split())
    return predicate["kind"]


def snapshot(call, target, clock=time.time, start=None):
    """The last finished run's answer. Starts the next run when the last is older than the interval."""
    validate(target)
    key = _key(target)
    with _LOCK:
        state = _STATE.setdefault(key, {"fails": 0, "error": None, "running": False})
        if state.get("throttled"):
            raise Throttled(state.pop("throttled"))
        due = state.get("checked") is None or clock() - state["checked"] >= interval_of(target)
        launch = due and not state["running"]
        if launch:
            state["running"] = True
            state["checked"] = clock()
        result = state.get("result")
        fails, error = state.get("fails", 0), state.get("error")
    if launch:
        if start is None:
            threading.Thread(target=_refresh, args=(key, call, target), daemon=True,
                             name="mcp-check").start()
        else:
            start(_refresh, key, call, target)
    snap = {"ref": _name(target), "pred": _pred_text(target["predicate"]), "closed": False,
            "failing": fails >= FAILING_AFTER, "error": error if fails >= FAILING_AFTER else None,
            "ready": result is not None, "holds": None, "digest": None, "value": None}
    if snap["ready"]:
        snap.update(result)
    return snap


def advance(old, new):
    """The cursor the engine saves: the last good holds and digest carry while a run is pending or
    failing, and the shown value is never saved."""
    if new["ready"]:
        return dict(new, value=None)
    return dict(new, holds=old.get("holds"), digest=old.get("digest"), value=None)


def diff(old, new):
    name = new["ref"]
    lines = []
    if new["failing"] and not old.get("failing"):
        lines.append("MCP call %s failing: %s" % (name, new["error"]))
    if old.get("failing") and not new["failing"] and new["ready"]:
        lines.append("MCP call %s reading again" % name)
    if not new["ready"]:
        return lines
    if new["pred"] == "changes":
        if old.get("digest") is not None and new["digest"] != old["digest"]:
            lines.append("MCP call %s: changed, value %s" % (name, new["value"]))
        return lines
    if old.get("holds") is not None and new["holds"] != old["holds"]:
        if new["holds"]:
            lines.append("MCP call %s: now %s, value %s" % (name, new["pred"], new["value"]))
        else:
            lines.append("MCP call %s: no longer %s, value %s" % (name, new["pred"], new["value"]))
    return lines
