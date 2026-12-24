"""The one definition of the process check menu: the kinds, their fields and how a check is validated.

Pure functions, stdlib only. A process watch carries its checks in its target; nothing else lists them.
"""

import json
import logging
import math
import os
import re
import subprocess
import sys

from watchwire_mcp.select import parse_select

try:
    from re import _parser as sre_parse
except ImportError:
    import sre_parse

KINDS = {
    "tmux_session": ("session",),
    "process": ("match",),
    "heartbeat_file": ("path", "max_age"),
    "log_match": ("path", "regex"),
    "changed": ("path",),
    "probe": ("probe",),
    "json_above": ("path", "key", "value"),
    "json_value": ("path", "select", "op"),
}
OPTIONAL = {"json_above": ("where",), "json_value": ("value",)}
JSON_OPS = ("above", "below", "equals", "differs", "present", "absent")
MAX_WHERE = 5
WHERE_TEXT_MAX = 200
NAME_RE = r"[A-Za-z0-9._:-]{1,64}"
MAX_CHECKS = 128
MAX_WILDCARD_PARTS = 2
REGEX_MAX = 256
REGEX_TEXT_MAX = 65536
REGEX_TIMEOUT = 2.0
PROTECTED_DIRS = (".claude", ".ssh", ".certs", ".gnupg", ".aws", ".docker", ".kube", ".config", ".azure",
                  ".password-store", ".gem", ".cargo", ".gcloud", ".terraform.d", ".mozilla", ".pki",
                  "credentials")
PROTECTED_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".vault")
PROTECTED_FILES = (".netrc", ".git-credentials", ".npmrc", ".pypirc", ".pgpass", ".claude.json", ".vault-token",
                   ".htpasswd", ".my.cnf", ".boto", ".s3cfg", ".dockercfg", ".terraformrc", ".gitconfig",
                   ".zhistory", ".viminfo", ".lesshst", "credentials.json", ".credentials.json")
PROTECTED_PREFIXES = ("id_", ".env", ".claude-config")
log = logging.getLogger(__name__)
_CHILD = (
    "import json, re, sys\n"
    "d = json.load(sys.stdin)\n"
    "m = re.search(d['pattern'], d['text'])\n"
    "print(json.dumps([m is not None, None if m is None else "
    "(m.group(1) if m.re.groups else m.group(0))]))\n"
)
_REPEATS = tuple(getattr(sre_parse, name) for name in ("MAX_REPEAT", "MIN_REPEAT",
                                                       "POSSESSIVE_REPEAT")
                 if hasattr(sre_parse, name))
_BACKREFS = tuple(getattr(sre_parse, name) for name in ("GROUPREF", "GROUPREF_EXISTS")
                  if hasattr(sre_parse, name))


def _is_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _subpatterns(value):
    if isinstance(value, sre_parse.SubPattern):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _subpatterns(item)


def _unsafe(sub, inside_repeat):
    for op, value in sub.data:
        if op in _BACKREFS:
            return True
        repeats = op in _REPEATS and value[1] > 1
        if repeats and inside_repeat:
            return True
        for child in _subpatterns(value):
            if _unsafe(child, inside_repeat or repeats):
                return True
    return False


def regex_too_complex(pattern):
    """True for a pattern the poller must not run: over REGEX_MAX characters, a backreference, or a
    repeat nested in another repeat. The caller checks that the pattern compiles first."""
    if len(pattern) > REGEX_MAX:
        return True
    return _unsafe(sre_parse.parse(pattern), False)


def bounded_search(pattern, text, timeout=None):
    """(matched, value) for re.search over the first REGEX_TEXT_MAX characters, run in a child process
    killed after timeout seconds, REGEX_TIMEOUT when none is given. A timed-out or failed search is
    (False, None) with one WARNING that names neither the pattern nor the text."""
    if timeout is None:
        timeout = REGEX_TIMEOUT
    payload = json.dumps({"pattern": pattern, "text": text[:REGEX_TEXT_MAX]})
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", _CHILD], input=payload,
                              capture_output=True, text=True, timeout=timeout, env={})
    except subprocess.TimeoutExpired:
        log.warning("owner regex timed out after %.1f s", timeout)
        return False, None
    except OSError:
        log.warning("owner regex search failed")
        return False, None
    if proc.returncode != 0:
        log.warning("owner regex search failed")
        return False, None
    try:
        matched, value = json.loads(proc.stdout)
    except (ValueError, TypeError):
        log.warning("owner regex search failed")
        return False, None
    return bool(matched), value


KB_STORE_DIR_RE = r"kb-store(-[a-z0-9][a-z0-9.-]{0,62})?"


def kb_topic_file(path):
    """True only for one knowledge topic file, ~/.claude/kb-store[-<host>]/knowledge/<key>.md, with no glob, hidden name or tracker."""
    parts = path[2:].split("/")
    lowered = [part.lower() for part in parts]
    return (len(parts) == 4 and lowered[0] == ".claude" and re.fullmatch(KB_STORE_DIR_RE, lowered[1]) is not None
            and lowered[2] == "knowledge" and parts[3] != "" and not parts[3].startswith(".")
            and not any(ch in parts[3] for ch in "*?[") and "tracker" not in lowered[3]
            and lowered[3].endswith(".md"))


def timings_file(path):
    """True only for test run timings, ~/.claude/test-timings/<suite>/run-<text>.jsonl; only the last part
    may hold glob characters, and the suite is a plain name."""
    parts = path[2:].split("/")
    return (len(parts) == 4 and parts[0] == ".claude" and parts[1] == "test-timings"
            and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", parts[2]) is not None
            and re.fullmatch(r"run-[A-Za-z0-9*?._-]*\.jsonl", parts[3]) is not None)


def _protected(path):
    """True for a path under ~/ that a watch must never read: a secret directory, the macOS keychain
    directory, a glob that could reach a dot directory, or a key, certificate, vault, env, history or
    credential file."""
    parts = path[2:].split("/")
    lowered = [part.lower() for part in parts]
    if not kb_topic_file(path) and any(part in PROTECTED_DIRS for part in lowered):
        return True
    if any(a == "library" and b == "keychains" for a, b in zip(lowered, lowered[1:])):
        return True
    if any(part.startswith(".") and any(ch in part for ch in "*?[") for part in parts):
        return True
    last = lowered[-1]
    return (last.endswith(PROTECTED_SUFFIXES) or last.startswith(PROTECTED_PREFIXES) or last.endswith(".env")
            or last.endswith("_history") or last in PROTECTED_FILES)


def real_path_protected(path, allow_kb_topic=False, allow_timings=False):
    """True when PATH, a ~/ path or one glob match of it, resolves through symlinks to a protected
    location under the home directory. The pusher asks this before every read. A path that resolves
    outside home is judged by the operating system's own permissions, not here. A topic file reads as
    protected unless the caller is a changed glob (allow_kb_topic), and a test timings file unless the
    caller is a json_above check (allow_timings)."""
    home = os.path.realpath(os.path.expanduser("~"))
    real = os.path.realpath(os.path.expanduser(path))
    if not real.startswith(home + os.sep):
        return False
    rel = "~/" + real[len(home) + 1:]
    if not allow_kb_topic and kb_topic_file(rel):
        return True
    if allow_timings and timings_file(rel):
        return False
    return _protected(rel)


def _scalar(value):
    return isinstance(value, bool) or _is_number(value) or (
        isinstance(value, str) and len(value) <= WHERE_TEXT_MAX)


def _validate_where(check, name):
    if "where" not in check:
        return
    where = check["where"]
    if (not isinstance(where, dict) or not 1 <= len(where) <= MAX_WHERE
            or not all(isinstance(k, str) and k and _scalar(v) for k, v in where.items())):
        raise ValueError("check %s where must be an object of 1 to %d keys, each a string, number or bool"
                         % (name, MAX_WHERE))


def _validate_json_value(check, name):
    steps = parse_select(check["select"], label="check %s select" % name)
    if "*" in steps:
        raise ValueError("check %s select may not use [*]" % name)
    op = check["op"]
    if op not in JSON_OPS:
        raise ValueError("check %s op must be above, below, equals, differs, present or absent" % name)
    if op in ("present", "absent"):
        if "value" in check:
            raise ValueError("check %s takes no value with op %s" % (name, op))
        return
    value = check.get("value")
    if op in ("above", "below"):
        if not _is_number(value) or not math.isfinite(value):
            raise ValueError("check %s value must be a number" % name)
    elif not (isinstance(value, bool) or (_is_number(value) and math.isfinite(value))
              or (isinstance(value, str) and 1 <= len(value) <= 200)):
        raise ValueError("check %s value must be a string, number or bool" % name)


def validate_check(check):
    if not isinstance(check, dict):
        raise ValueError("check must be a JSON object")
    if "name" not in check or "kind" not in check:
        raise ValueError("check missing key: name or kind")
    name = check["name"]
    if not isinstance(name, str) or not re.fullmatch(NAME_RE, name):
        raise ValueError("check name is invalid: must match [A-Za-z0-9._:-]{1,64}")
    kind = check["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("unknown check kind: %s" % (kind,))
    fields = KINDS[kind]
    missing = [field for field in fields if field not in check]
    if missing:
        raise ValueError("check %s missing key: %s" % (name, missing[0]))
    unknown = sorted(set(check) - set(fields) - set(OPTIONAL.get(kind, ())) - {"name", "kind"})
    if unknown:
        raise ValueError("check %s has unknown key: %s" % (name, unknown[0]))
    for field in fields:
        value = check[field]
        if field == "max_age":
            if not _is_number(value) or not value > 0:
                raise ValueError("check %s max_age must be a positive number" % name)
        elif kind == "json_above" and field == "value":
            if not _is_number(value) or not math.isfinite(value):
                raise ValueError("check %s value must be a number" % name)
        elif field == "key" and isinstance(value, str) and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value):
            raise ValueError("check %s key must be 1 to 64 letters, digits, _ . -" % name)
        elif not isinstance(value, str) or not value:
            raise ValueError("check %s %s must be a non-empty string" % (name, field))
    if kind in ("heartbeat_file", "log_match", "changed", "json_above", "json_value"):
        path = check["path"]
        if not path.startswith("~/") or ".." in path.split("/"):
            raise ValueError("check %s path must start with ~/ and have no .. segment" % name)
        if _protected(path) and not (kind == "json_above" and timings_file(path)):
            raise ValueError("check %s path reads a protected location" % name)
        if kind != "changed" and kb_topic_file(path):
            raise ValueError("check %s path reads a protected location" % name)
        if kind == "json_value" and any(ch in path for ch in "*?["):
            raise ValueError("check %s path may not hold a wildcard" % name)
    if kind == "json_value":
        _validate_json_value(check, name)
    if kind in ("changed", "json_above"):
        path = check["path"]
        if "**" in path:
            raise ValueError("check %s path may not use **" % name)
        wild = [part for part in path.split("/") if any(ch in part for ch in "*?[")]
        if len(wild) > MAX_WILDCARD_PARTS:
            raise ValueError("check %s path has more than %d wildcard parts" % (name, MAX_WILDCARD_PARTS))
    if kind == "json_above":
        _validate_where(check, name)
    if kind == "probe" and not re.fullmatch(NAME_RE, check["probe"]):
        raise ValueError("check %s probe must match [A-Za-z0-9._:-]{1,64}" % name)
    if kind == "log_match":
        try:
            re.compile(check["regex"])
        except re.error:
            raise ValueError("check %s regex does not compile" % name)
        if regex_too_complex(check["regex"]):
            raise ValueError("check %s regex is too complex" % name)


def validate_checks(checks):
    if not isinstance(checks, list) or not checks:
        raise ValueError("checks must be a non-empty list")
    if len(checks) > MAX_CHECKS:
        raise ValueError("checks holds more than %d names" % MAX_CHECKS)
    for check in checks:
        validate_check(check)
    names = [check["name"] for check in checks]
    if len(set(names)) != len(names):
        raise ValueError("check names must be unique")


def definition(check):
    return {key: value for key, value in check.items() if key != "name"}
