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
import unicodedata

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
PLAIN_SECRET_DIRS = ("ssh", "gnupg", "password-store")
PROTECTED_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".vault", ".keychain")
PROTECTED_FILES = (".netrc", ".git-credentials", ".npmrc", ".pypirc", ".pgpass", ".claude.json", ".vault-token",
                   ".htpasswd", ".my.cnf", ".boto", ".s3cfg", ".dockercfg", ".terraformrc", ".gitconfig",
                   ".zhistory", ".viminfo", ".lesshst", "credentials.json", ".credentials.json")
PROTECTED_PREFIXES = ("id_", ".env", ".claude-config")
KEY_NAMES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_xmss")
PROTECTED_PAIRS = (("library", "keychains"), (".claude-swap-backup", "sequence.json"))
COPY_WORDS = ("bak", "backup", "backups", "old", "orig", "original", "save", "saved", "copy", "tmp", "temp",
              "prev", "previous", "swp", "swo", "new")
REFUSAL_CODES = ("shape", "name", "kind", "missing_key", "unknown_key", "characters", "value", "path",
                 "regex", "where", "select")
log = logging.getLogger(__name__)
_CHILD = (
    "import json, re, sys\n"
    "d = json.load(sys.stdin)\n"
    "m = re.search(d['pattern'], d['text'], d.get('flags', 0))\n"
    "print(json.dumps([m is not None, None if m is None else "
    "(m.group(1) if m.re.groups else m.group(0))]))\n"
)
_REPEATS = tuple(getattr(sre_parse, name) for name in ("MAX_REPEAT", "MIN_REPEAT",
                                                       "POSSESSIVE_REPEAT")
                 if hasattr(sre_parse, name))
_BACKREFS = tuple(getattr(sre_parse, name) for name in ("GROUPREF", "GROUPREF_EXISTS")
                  if hasattr(sre_parse, name))


class CheckRefused(ValueError):
    """A check that is not valid. code is one of REFUSAL_CODES and holds nothing the check held, so it is
    safe to log; the message may quote the check."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _is_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _too_big(value):
    """True for a whole number no float can hold."""
    return isinstance(value, int) and abs(value) > sys.float_info.max


def _finite(value):
    return _is_number(value) and not _too_big(value) and math.isfinite(value)


def _bad_text(value):
    """True when a string anywhere in value, a dict key included, holds NUL or a lone surrogate: no path
    or argument may hold either."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if any(ch == "\x00" or unicodedata.category(ch) == "Cs" for ch in item):
                return True
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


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


def _search_once(pattern, text, timeout, flags):
    """(ran, matched, value) for one subprocess re.search call over exactly the text given. ran is False
    on a timeout, a failed start, a nonzero exit, or output that does not parse — every case bounded_search
    folds into (False, None); matched and value are meaningless when ran is False."""
    payload = json.dumps({"pattern": pattern, "text": text, "flags": flags})
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", _CHILD], input=payload,
                              capture_output=True, text=True, timeout=timeout, env={})
    except subprocess.TimeoutExpired:
        log.warning("owner regex timed out after %.1f s", timeout)
        return False, False, None
    except OSError:
        log.warning("owner regex search failed")
        return False, False, None
    if proc.returncode != 0:
        log.warning("owner regex search failed")
        return False, False, None
    try:
        matched, value = json.loads(proc.stdout)
    except (ValueError, TypeError):
        log.warning("owner regex search failed")
        return False, False, None
    return True, bool(matched), value


def bounded_search(pattern, text, timeout=None, flags=0):
    """(matched, value) for re.search over the first REGEX_TEXT_MAX characters, run in a child process
    killed after timeout seconds, REGEX_TIMEOUT when none is given. A timed-out or failed search is
    (False, None) with one WARNING that names neither the pattern nor the text. flags is an int of
    re flag bits (e.g. re.MULTILINE), passed through to the child's own re.search call."""
    if timeout is None:
        timeout = REGEX_TIMEOUT
    _ran, matched, value = _search_once(pattern, text[:REGEX_TEXT_MAX], timeout, flags)
    return matched, value


def resolved_search(pattern, text, timeout=None, flags=0):
    """(resolved, matched, value) for re.search over the WHOLE of text, with no REGEX_TEXT_MAX cut, the
    same subprocess-isolated, timed-out way as bounded_search. resolved is False when the child timed out
    or could not answer; matched is then always False and must never be read as a real no-match, and a
    negated predicate must never turn an unresolved answer into a match. Use this, not bounded_search,
    when the caller must search all of a text it does not itself bound the size of — such as a kb topic's
    body — rather than silently read less than all of it as the whole answer."""
    if timeout is None:
        timeout = REGEX_TIMEOUT
    return _search_once(pattern, text, timeout, flags)


KB_STORE_DIR_RE = r"kb-store(-[a-z0-9][a-z0-9.-]{0,62})?"


def _fold(part):
    """PART as a disk that ignores case and letter forms compares it: compatibility forms mapped, case folded
    and invisible format characters dropped. lower() alone leaves the long s as it is and a full-width letter
    full-width, and such a disk opens `.ssh` under either."""
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", part).casefold())
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Cf")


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
    """True for a path under ~/ that a watch must never read: a secret directory or a copy of one, the
    macOS keychain directory, the account list of claude-swap or a copy of either, a glob that could reach a
    dot directory, or a key, certificate, vault, keychain, env, history or credential file."""
    parts = [part for part in path[2:].split("/") if part not in ("", ".")]
    if not parts:
        return False
    folded = [_fold(part) for part in parts]
    if not kb_topic_file(path) and (any(part in PROTECTED_DIRS for part in folded)
                                    or any(_folder_copy(part, entry) for part in folded[:-1] for entry in PROTECTED_DIRS)):
        return True
    if any(_copy_of(first, folder.lstrip(".")) and _copy_of(second, held)
           for first, second in zip(folded, folded[1:]) for folder, held in PROTECTED_PAIRS):
        return True
    if any(fold.startswith(".") and any(ch in part for ch in "*?[") for part, fold in zip(parts, folded)):
        return True
    return _protected_name(folded[-1])


def _folder_copy(part, entry):
    """True when the folder name part is entry kept as a copy, with or without entry's leading dot:
    `.ssh.bak`, `ssh-old`, `docker-backup`. With no dot and no copy word it is an ordinary folder, such as
    `config` or `docker`, unless PLAIN_SECRET_DIRS names it."""
    bare = entry.lstrip(".")
    return _copy_of(part, entry) or (_copy_of(part, bare)
                                     and (bare in PLAIN_SECRET_DIRS or _words(part) != _words(bare)))


def _copy_of(name, entry):
    """True when name is entry kept as a copy: entry alone, or entry with a copy word or a number set off
    before or after it. `.ssh.bak`, `.kube-old2`, `netrc 2`, `copy of .ssh` and `old_netrc` are copies.
    `.claude-swap-backup`, `.docker-desktop` and `boto.log` are names of their own."""
    start = name.find(entry)
    while start != -1:
        if _copy_lead(name[:start], entry) and _copy_tail(name[start + len(entry):]):
            return True
        start = name.find(entry, start + 1)
    return False


def _words(text):
    """The runs of letters and digits in text."""
    return "".join(ch if ch.isalnum() else " " for ch in text).split()


def _copy_word(word):
    """True for a number, or a copy word with or without a number after it: `2`, `bak`, `old2`."""
    return word.isdigit() or word.rstrip("0123456789") in COPY_WORDS


def _copy_tail(tail):
    """True when what follows the entry is nothing, only separators, or a separator and then a copy word."""
    words = _words(tail)
    return not tail or (not tail[0].isalnum() and (not words or _copy_word(words[0])))


def _copy_lead(lead, entry):
    """True when what comes before the entry is nothing, only separators, or a copy word set off from it.
    `copy of` counts as the copy word."""
    words = _words(lead)
    if words[-2:] == ["copy", "of"]:
        words = words[:-1]
    set_off = not lead or not lead[-1].isalnum() or not entry[0].isalnum()
    return set_off and (not words or _copy_word(words[-1]))


def _leading_run(piece):
    """The letters and digits piece starts with."""
    end = 0
    while end < len(piece) and piece[end].isalnum():
        end += 1
    return piece[:end]


def _protected_name(name):
    """True for a folded file name that is a key, certificate, vault, keychain, env, history or credential file, or a
    copy kept under a longer name: `old_id_rsa`, `_netrc`, `netrc.bak`, `server.key_bak`, `.netrc~`,
    `prod.credentials.json`."""
    pieces = [piece.rstrip("~") for piece in name.split(".")]
    bare = name.lstrip("._")
    return (name.startswith(PROTECTED_PREFIXES + PROTECTED_FILES)
            or bare.startswith("id_") or any(key in name for key in KEY_NAMES + ("credentials.json",))
            or any(_copy_of(bare, entry.lstrip("._")) for entry in PROTECTED_FILES)
            or any("." + _leading_run(piece) in PROTECTED_SUFFIXES + (".env",) for piece in pieces[1:])
            or any(piece.endswith("_history") for piece in pieces))


def _below_home(real, home):
    """REAL's parts below the home directory, or None when REAL is not under it. The disk decides: an
    ancestor is home when it is the same directory, however the path to it is spelled."""
    parts, here = [], real
    while True:
        parent, name = os.path.split(here)
        if parent == here:
            return None
        parts.append(name)
        try:
            if os.path.samefile(parent, home):
                return parts[::-1]
        except (FileNotFoundError, NotADirectoryError) as exc:
            log.debug("%s skipped %s", "_below_home", type(exc).__name__)
        here = parent


def _stored_names(parent, name):
    """The names PARENT's own listing holds for the entry NAME opens. A disk that ignores letter forms
    opens one entry under many spellings, and its listing holds the spelling it was saved under. The
    answer is the typed name alone when it is plain ASCII (case is all a disk folds there, and _fold
    knows case), when the listing cannot be read, or when nothing is there."""
    if name.isascii():
        return [name]
    try:
        want = os.lstat(os.path.join(parent, name))
        with os.scandir(parent) as entries:
            names = sorted(entry.name for entry in entries)
    except OSError as exc:
        log.debug("%s skipped %s", "_stored_names", type(exc).__name__)
        return [name]
    same = []
    for other in names:
        try:
            got = os.lstat(os.path.join(parent, other))
        except OSError as exc:
            log.debug("%s skipped %s", "_stored_names entry", type(exc).__name__)
            continue
        if (got.st_dev, got.st_ino) == (want.st_dev, want.st_ino):
            same.append(other)
    return same or [name]


def real_path_protected(path, allow_kb_topic=False, allow_timings=False):
    """True when PATH, a ~/ path or one glob match of it, resolves through symlinks to a protected
    location under the home directory. The pusher asks this before every read. The disk decides what
    PATH names, not its spelling: it is under home when an ancestor is the home directory itself, and each
    part is judged under every name the disk stores it by as well as how it was typed. A path that resolves outside home
    is judged by the operating system's own permissions, not here. A topic file reads as protected unless
    the caller is a changed glob (allow_kb_topic), and a test timings file unless the caller is a json_above
    check (allow_timings). A path that cannot be resolved is protected."""
    try:
        return _resolves_protected(path, allow_kb_topic, allow_timings)
    except (OSError, ValueError) as exc:
        log.debug("%s unresolved %s", "real_path_protected", type(exc).__name__)
        return True


def _resolves_protected(path, allow_kb_topic, allow_timings):
    home = os.path.realpath(os.path.expanduser("~"))
    typed = _below_home(os.path.realpath(os.path.expanduser(path)), home)
    if typed is None:
        return False
    spellings, here = [typed], home
    for index, part in enumerate(typed):
        spellings += [typed[:index] + [name] + typed[index + 1:] for name in _stored_names(here, part)
                      if name != part]
        here = os.path.join(here, part)
    for parts in spellings:
        rel = "~/" + "/".join(parts)
        if not allow_kb_topic and kb_topic_file(rel):
            return True
        if not (allow_timings and timings_file(rel)) and _protected(rel):
            return True
    return False


def _scalar(value):
    return isinstance(value, bool) or _finite(value) or (
        isinstance(value, str) and len(value) <= WHERE_TEXT_MAX)


def _validate_where(check, name):
    if "where" not in check:
        return
    where = check["where"]
    if (not isinstance(where, dict) or not 1 <= len(where) <= MAX_WHERE
            or not all(isinstance(k, str) and k and _scalar(v) for k, v in where.items())):
        raise CheckRefused("where", "check %s where must be an object of 1 to %d keys, each a string, number or bool"
                           % (name, MAX_WHERE))


def _validate_json_value(check, name):
    try:
        steps = parse_select(check["select"], label="check %s select" % name)
    except ValueError as exc:
        raise CheckRefused("select", str(exc)) from exc
    if "*" in steps:
        raise CheckRefused("select", "check %s select may not use [*]" % name)
    op = check["op"]
    if op not in JSON_OPS:
        raise CheckRefused("value", "check %s op must be above, below, equals, differs, present or absent" % name)
    if op in ("present", "absent"):
        if "value" in check:
            raise CheckRefused("value", "check %s takes no value with op %s" % (name, op))
        return
    value = check.get("value")
    if op in ("above", "below"):
        if not _finite(value):
            raise CheckRefused("value", "check %s value must be a number" % name)
    elif not (isinstance(value, bool) or _finite(value)
              or (isinstance(value, str) and 1 <= len(value) <= 200)):
        raise CheckRefused("value", "check %s value must be a string, number or bool" % name)


def validate_check(check):
    if not isinstance(check, dict):
        raise CheckRefused("shape", "check must be a JSON object")
    if "name" not in check or "kind" not in check:
        raise CheckRefused("missing_key", "check missing key: name or kind")
    name = check["name"]
    if not isinstance(name, str) or not re.fullmatch(NAME_RE, name):
        raise CheckRefused("name", "check name is invalid: must match [A-Za-z0-9._:-]{1,64}")
    kind = check["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise CheckRefused("kind", "unknown check kind: %s" % (kind,))
    fields = KINDS[kind]
    missing = [field for field in fields if field not in check]
    if missing:
        raise CheckRefused("missing_key", "check %s missing key: %s" % (name, missing[0]))
    unknown = sorted(set(check) - set(fields) - set(OPTIONAL.get(kind, ())) - {"name", "kind"})
    if unknown:
        raise CheckRefused("unknown_key", "check %s has unknown key: %s" % (name, unknown[0]))
    for field in fields + OPTIONAL.get(kind, ()):
        if field in check and _bad_text(check[field]):
            raise CheckRefused("characters", "check %s %s holds a character that is not allowed" % (name, field))
    for field in fields:
        value = check[field]
        if field == "max_age":
            if not _finite(value) or not value > 0:
                raise CheckRefused("value", "check %s max_age must be a positive number" % name)
        elif kind == "json_above" and field == "value":
            if not _finite(value):
                raise CheckRefused("value", "check %s value must be a number" % name)
        elif field == "key" and isinstance(value, str) and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value):
            raise CheckRefused("value", "check %s key must be 1 to 64 letters, digits, _ . -" % name)
        elif not isinstance(value, str) or not value:
            raise CheckRefused("value", "check %s %s must be a non-empty string" % (name, field))
    if kind in ("heartbeat_file", "log_match", "changed", "json_above", "json_value"):
        path = check["path"]
        if not path.startswith("~/") or ".." in path.split("/"):
            raise CheckRefused("path", "check %s path must start with ~/ and have no .. segment" % name)
        if _protected(path) and not (kind == "json_above" and timings_file(path)):
            raise CheckRefused("path", "check %s path reads a protected location" % name)
        if kind != "changed" and kb_topic_file(path):
            raise CheckRefused("path", "check %s path reads a protected location" % name)
        if kind == "json_value" and any(ch in path for ch in "*?["):
            raise CheckRefused("path", "check %s path may not hold a wildcard" % name)
    if kind == "json_value":
        _validate_json_value(check, name)
    if kind in ("changed", "json_above"):
        path = check["path"]
        if "**" in path:
            raise CheckRefused("path", "check %s path may not use **" % name)
        wild = [part for part in path.split("/") if any(ch in part for ch in "*?[")]
        if len(wild) > MAX_WILDCARD_PARTS:
            raise CheckRefused("path", "check %s path has more than %d wildcard parts" % (name, MAX_WILDCARD_PARTS))
    if kind == "json_above":
        _validate_where(check, name)
    if kind == "probe" and not re.fullmatch(NAME_RE, check["probe"]):
        raise CheckRefused("value", "check %s probe must match [A-Za-z0-9._:-]{1,64}" % name)
    if kind == "log_match":
        try:
            re.compile(check["regex"])
            too_complex = regex_too_complex(check["regex"])
        except (re.error, OverflowError, RecursionError):
            raise CheckRefused("regex", "check %s regex does not compile" % name)
        if too_complex:
            raise CheckRefused("regex", "check %s regex is too complex" % name)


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
