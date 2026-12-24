"""Azure watch adapter: one named check that runs read-only az commands and tests a predicate.

The watch holds the check: its az argument lists, its predicate and its interval. No shell is used.
A poll never waits for az: snapshot() answers from the last finished run and starts the next run on
a background thread when the last one is older than the check's interval. A failed run keeps the
last good answer and is never read as a change; three failed runs in a row are reported once.
"""

import logging
import ast
import hashlib
import json
import operator
import os
import shutil
import subprocess
import threading
import time
import urllib.parse

from watchwire_mcp import config
from watchwire_mcp.engine import HTTP_429_TEXT

log = logging.getLogger(__name__)

SOURCE = "azure"
MOUNT = None
MIN_POLL = 60
MIN_INTERVAL = 300
DEFAULT_INTERVAL = 3600
MAX_INTERVAL = 86400
TIMEOUT = 120
MAX_COMMANDS = 5
MAX_TOKENS = 40
MAX_TOKEN_CHARS = 400
MAX_OUTPUT = 1048576
FAILING_AFTER = 3
KINDS = ("appears", "disappears", "changes", "above", "below", "expr")
# An expr predicate names each command's answer by position: a is the first command, b the second.
EXPR_NAMES = ("a", "b", "c", "d", "e")
MAX_EXPR_CHARS = 200
MAX_EXPR_NODES = 60
_ARITHMETIC = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
               ast.Div: operator.truediv}
_COMPARE = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
            ast.Eq: operator.eq, ast.NotEq: operator.ne}
READ_VERBS = ("list", "show", "get")
REST_HOST = "management.azure.com"
# A command or url that names one of these could return a credential, so it is refused.
SECRET_WORDS = ("key", "secret", "credential", "token", "password", "connection-string",
                "connectionstring", "sas", "appsettings", "publishing", "kubeconfig")
REFUSED_GROUPS = ("login", "logout", "account", "config", "configure", "extension", "upgrade",
                  "interactive", "keyvault", "ssh", "bicep", "init", "feedback")
# az accepts any unambiguous prefix of a long flag, so a long flag is refused when it is a prefix
# of one of these, not only when it equals one.
REFUSED_FLAGS = ("--debug", "--output", "-o", "--file", "-f")
# Flags that carry a credential value. A watch target is stored and listed, so it may hold none.
CREDENTIAL_FLAGS = ("--account-key", "--sas-token", "--connection-string", "--password", "-p",
                    "--client-secret", "--secret", "--token", "--key", "--credential")
# az rest takes these flags and no others, each at most once, so nothing but one GET can be sent.
REST_FLAGS = ("--method", "-m", "--url", "--uri", "-u", "--query")
READ_COMMANDS = (("graph", "query"),)
THROTTLE_MARK = "toomanyrequests"

_LOCK = threading.Lock()
_STATE = {}


class Throttled(RuntimeError):
    """az answered with a rate limit. The engine stops the watch and never retries it."""


def az_path():
    """The az binary this instance runs: WATCHWIRE_AZ_BIN when set, else az on PATH, else None."""
    configured = (config.env("AZ_BIN") or "").strip()
    if configured:
        return configured if os.path.isfile(configured) and os.access(configured, os.X_OK) else None
    return shutil.which("az")


def _has_secret_word(text):
    lowered = text.lower()
    return any(word in lowered for word in SECRET_WORDS)


def _names(flag, refused):
    """True when flag is one of refused, or a form az would read as one of them: a shortened long
    flag (--out), or a short flag with its value attached (-otsv)."""
    if flag in refused:
        return True
    if not flag.startswith("--"):
        return flag[:2] in refused
    return len(flag) > 2 and any(name.startswith(flag) for name in refused if name.startswith("--"))


def _flag_value(argv, names):
    """The value after the first of names in argv, or None."""
    for index, token in enumerate(argv):
        if token in names and index + 1 < len(argv):
            return argv[index + 1]
        for name in names:
            if name.startswith("--") and token.startswith(name + "="):
                return token[len(name) + 1:]
    return None


def _check_rest(argv):
    flags = [token.split("=", 1)[0] for token in argv[1:] if token.startswith("-")]
    for flag in flags:
        if flag not in REST_FLAGS:
            raise ValueError("azure rest flag not allowed: %s" % flag[:40])
    for group in (("--method", "-m"), ("--url", "--uri", "-u"), ("--query",)):
        if sum(flags.count(name) for name in group) > 1:
            raise ValueError("azure rest flag given twice: %s" % group[0])
    method = _flag_value(argv, ("--method", "-m"))
    if method is None or method.lower() != "get":
        raise ValueError("azure rest command must say --method get")
    url = _flag_value(argv, ("--url", "--uri", "-u"))
    if url is None:
        raise ValueError("azure rest command needs --url")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() != REST_HOST or "@" in parts.netloc:
        raise ValueError("azure rest url must be https://%s" % REST_HOST)
    if _has_secret_word(parts.path):
        raise ValueError("azure command may not read a credential")


def _check_command(argv):
    if not isinstance(argv, list) or not argv or len(argv) > MAX_TOKENS:
        raise ValueError("azure command must be a list of 1 to %d strings" % MAX_TOKENS)
    for token in argv:
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_CHARS:
            raise ValueError("azure command must be a list of 1 to %d strings" % MAX_TOKENS)
        if token.split("=", 1)[-1].startswith("@") or "\x00" in token or "\n" in token:
            raise ValueError("azure command token not allowed: %s" % token[:40])
    words = []
    for token in argv:
        if token.startswith("-"):
            break
        words.append(token)
    if not words:
        raise ValueError("azure command must start with a command name, not a flag")
    if words[0].lower() in ("az", "/usr/bin/az"):
        raise ValueError("azure command starts after az: leave az out")
    for token in argv:
        if not token.startswith("-"):
            continue
        name = token.split("=", 1)[0]
        if _names(name, CREDENTIAL_FLAGS) or (name.startswith("--") and _has_secret_word(name)):
            raise ValueError("azure command may not carry a credential: %s" % name[:40])
        if _names(name, REFUSED_FLAGS):
            raise ValueError("azure command flag not allowed: %s" % name[:40])
    if words[0].lower() in REFUSED_GROUPS:
        raise ValueError("azure command group not allowed: %s" % words[0])
    if any(_has_secret_word(word) for word in words):
        raise ValueError("azure command may not read a credential")
    if words == ["rest"]:
        _check_rest(argv)
        return
    if tuple(word.lower() for word in words) in READ_COMMANDS:
        return
    verb = words[-1].lower()
    if not (verb in READ_VERBS or any(verb.startswith(read + "-") for read in READ_VERBS)):
        raise ValueError("azure command must be read-only (list, show, get, graph query or rest --method get): %s"
                         % " ".join(words))


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse_expr(text, commands):
    """The checked syntax tree of an expr predicate. Raises ValueError unless it is a true-or-false
    expression of numbers, strings, the names a to e, + - * /, comparisons, and, or and not."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_EXPR_CHARS:
        raise ValueError("azure expr must be 1 to %d characters" % MAX_EXPR_CHARS)
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        raise ValueError("azure expr does not parse") from None
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_EXPR_NODES:
        raise ValueError("azure expr is too long")
    allowed = EXPR_NAMES[:commands]
    for node in nodes:
        if isinstance(node, ast.Name):
            if node.id not in allowed:
                raise ValueError("azure expr name must be one of %s: %s"
                                 % (", ".join(allowed), node.id[:20]))
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float, str)):
                raise ValueError("azure expr holds a value that is not a number or a string")
        elif isinstance(node, ast.BinOp):
            if type(node.op) not in _ARITHMETIC:
                raise ValueError("azure expr uses an operator that is not allowed")
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.Not, ast.USub)):
                raise ValueError("azure expr uses an operator that is not allowed")
        elif isinstance(node, ast.Compare):
            if any(type(op) not in _COMPARE for op in node.ops):
                raise ValueError("azure expr uses an operator that is not allowed")
        elif not isinstance(node, (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.Not, ast.USub,
                                   ast.Load) + tuple(_ARITHMETIC) + tuple(_COMPARE)):
            raise ValueError("azure expr uses something that is not allowed: %s"
                             % type(node).__name__)
    if not _gives_bool(tree.body):
        raise ValueError("azure expr must be a comparison, or comparisons joined by and, or, not")
    return tree


def _gives_bool(node):
    if isinstance(node, ast.Compare):
        return True
    if isinstance(node, ast.BoolOp):
        return all(_gives_bool(value) for value in node.values)
    return isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) and _gives_bool(node.operand)


def _operand(value):
    """One command's answer as an expr operand: a list holding one item stands for that item."""
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if _is_number(value) or isinstance(value, str):
        return value
    raise RuntimeError("az value is not a number or a string; narrow it with --query")


def _eval(node, names):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return names[node.id]
    if isinstance(node, ast.BoolOp):
        results = (_eval(value, names) for value in node.values)
        return all(results) if isinstance(node.op, ast.And) else any(results)
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, names)
        if isinstance(node.op, ast.Not):
            return not value
        if not _is_number(value):
            raise RuntimeError("azure expr does arithmetic on a value that is not a number")
        return -value
    if isinstance(node, ast.BinOp):
        left, right = _eval(node.left, names), _eval(node.right, names)
        if not (_is_number(left) and _is_number(right)):
            raise RuntimeError("azure expr does arithmetic on a value that is not a number")
        if isinstance(node.op, ast.Div) and right == 0:
            raise RuntimeError("azure expr divides by zero")
        return _ARITHMETIC[type(node.op)](left, right)
    left = _eval(node.left, names)
    for op, comparator in zip(node.ops, node.comparators):
        right = _eval(comparator, names)
        if isinstance(op, (ast.Eq, ast.NotEq)):
            if (left == right) != isinstance(op, ast.Eq):
                return False
        elif _is_number(left) and _is_number(right):
            if not _COMPARE[type(op)](left, right):
                return False
        else:
            raise RuntimeError("azure expr orders a value that is not a number")
        left = right
    return True


def interval_of(target):
    return target.get("interval", DEFAULT_INTERVAL)


def _field(target, key):
    """A required target key's value, or None when the key is absent, so validate refuses it."""
    return target[key] if key in target else None


def _check_name_ok(check):
    return isinstance(check, str) and 1 <= len(check) <= 64 and all(ch.isalnum() or ch in "._:-" for ch in check)


def validate(target):
    """Raise ValueError unless target is a runnable, read-only check."""
    check = _field(target, "check")
    if not _check_name_ok(check):
        raise ValueError("azure check must be 1 to 64 characters of letters, digits, . _ : -")
    commands = _field(target, "az")
    if not isinstance(commands, list) or not 1 <= len(commands) <= MAX_COMMANDS:
        raise ValueError("azure az must be a list of 1 to %d commands" % MAX_COMMANDS)
    for argv in commands:
        _check_command(argv)
    predicate = _field(target, "predicate")
    if not isinstance(predicate, dict) or predicate.get("kind") not in KINDS:
        raise ValueError("azure predicate kind must be appears, disappears, changes, above, below "
                         "or expr")
    kind = predicate["kind"]
    if kind in ("above", "below"):
        value = predicate.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("azure predicate value must be a number for above and below")
        if set(predicate) != {"kind", "value"}:
            raise ValueError("azure predicate takes only kind and value")
        if len(commands) != 1:
            raise ValueError("azure above and below take exactly one command")
    elif kind == "expr":
        if set(predicate) != {"kind", "when"}:
            raise ValueError("azure predicate expr takes only kind and when")
        parse_expr(predicate["when"], len(commands))
    elif set(predicate) != {"kind"}:
        raise ValueError("azure predicate %s takes only kind" % kind)
    interval = interval_of(target)
    if isinstance(interval, bool) or not isinstance(interval, int) or not (
            MIN_INTERVAL <= interval <= MAX_INTERVAL):
        raise ValueError("azure interval must be an integer %d to %d seconds"
                         % (MIN_INTERVAL, MAX_INTERVAL))


def _first_line(text):
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line[:160]
    return "no error text"


def default_call(tool, args, run=subprocess.run):
    """Run one az command with no shell and return its parsed JSON. Raises RuntimeError on any
    failure and Throttled on a rate limit."""
    if tool != "az":
        raise ValueError("azure tool must be az")
    _check_command(args["argv"])
    binary = az_path()
    if binary is None:
        raise RuntimeError("az is not installed")
    try:
        done = run([binary] + list(args["argv"]) + ["--output", "json", "--only-show-errors"],
                   capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise RuntimeError("az timed out after %d s" % TIMEOUT) from None
    except OSError as exc:
        raise RuntimeError("az did not start: %s" % type(exc).__name__) from None
    if done.returncode != 0:
        text = _first_line(done.stderr)
        stderr = done.stderr or ""
        if HTTP_429_TEXT.search(stderr) or THROTTLE_MARK in stderr.lower():
            raise Throttled("status 429 from az: %s" % text)
        raise RuntimeError("az exit %d: %s" % (done.returncode, text))
    out = done.stdout or ""
    if len(out) > MAX_OUTPUT:
        raise RuntimeError("az output over %d bytes; narrow it with --query" % MAX_OUTPUT)
    if not out.strip():
        return None
    try:
        return json.loads(out)
    except ValueError:
        raise RuntimeError("az output is not JSON") from None


def _key(target):
    return json.dumps({"az": target["az"], "predicate": target["predicate"]}, sort_keys=True)


def _empty(value):
    return value is None or value == "" or value == [] or value == {}


def evaluate(values, predicate):
    """(holds, digest, shown) for the finished run's values, one per command."""
    value = values[0] if len(values) == 1 else values
    digest = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]
    shown = (value if isinstance(value, str) else json.dumps(value, sort_keys=True))[:64]
    kind = predicate["kind"]
    if kind == "changes":
        return None, digest, shown
    if kind in ("appears", "disappears"):
        present = any(not _empty(item) for item in values)
        return (present if kind == "appears" else not present), digest, shown
    if kind == "expr":
        names = dict(zip(EXPR_NAMES, (_operand(item) for item in values)))
        return bool(_eval(parse_expr(predicate["when"], len(values)).body, names)), digest, shown
    number = value
    if isinstance(number, list) and len(number) == 1:
        number = number[0]
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        raise RuntimeError("az value is not a number; narrow it with --query")
    holds = number > predicate["value"] if kind == "above" else number < predicate["value"]
    return holds, digest, shown


def _refresh(key, call, target):
    """Run the check once and store the outcome. Logs the check name, outcome and duration only:
    az output and error text never reach the log."""
    started, read_at = time.monotonic(), int(time.time())
    try:
        values = [call("az", {"argv": argv}) for argv in target["az"]]
        result = dict(zip(("holds", "digest", "value"), evaluate(values, target["predicate"])))
        update = {"result": result, "read_at": read_at, "fails": 0, "error": None}
    except Throttled as exc:
        log.debug("%s failed %s", "_refresh", type(exc).__name__)
        update = {"throttled": str(exc)}
    except Exception as exc:
        log.debug("%s failed %s", "_refresh", type(exc).__name__)
        update = None
        error = "%s" % (str(exc)[:200] or type(exc).__name__)
        kind = type(exc).__name__
    ms = int((time.monotonic() - started) * 1000)
    check = _field(target, "check")
    name = check if _check_name_ok(check) else "<invalid>"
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
        log.warning("azure check failed check=%s error=%s fails=%d ms=%d", name, kind, fails, ms)
    elif "throttled" in update:
        log.warning("azure check throttled check=%s ms=%d", name, ms)
    else:
        log.info("azure check ok check=%s commands=%d holds=%s ms=%d", name, len(target["az"]), result["holds"], ms)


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
            text = state.pop("throttled")
            raise Throttled(text)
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
                             name="azure-check").start()
        else:
            start(_refresh, key, call, target)
    snap = {"ref": target["check"], "pred": _pred_text(target["predicate"]), "closed": False,
            "failing": fails >= FAILING_AFTER, "error": error if fails >= FAILING_AFTER else None,
            "ready": result is not None,
            "holds": None, "digest": None, "value": None}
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
        lines.append("Azure check %s failing: %s" % (name, new["error"]))
    if old.get("failing") and not new["failing"] and new["ready"]:
        lines.append("Azure check %s reading again" % name)
    if not new["ready"]:
        return lines
    if new["pred"] == "changes":
        if old.get("digest") is not None and new["digest"] != old["digest"]:
            lines.append("Azure check %s: changed, value %s" % (name, new["value"]))
        return lines
    if old.get("holds") is not None and new["holds"] != old["holds"]:
        if new["holds"]:
            lines.append("Azure check %s: now %s, value %s" % (name, new["pred"], new["value"]))
        else:
            lines.append("Azure check %s: no longer %s, value %s" % (name, new["pred"], new["value"]))
    return lines
