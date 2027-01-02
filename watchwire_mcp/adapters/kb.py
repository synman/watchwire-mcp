"""Knowledge-base watch adapter: one topic, read through the kb-mcp mount.

Pure functions only. The engine owns the cursor, so snapshot and diff hold no state. A topic that does
not exist yet is a state, not an error, so an owner can wait for one to be written.

Two optional target keys ride on top of the plain body-change wake: ``condition``, an edge-triggered
regex predicate over the body (wakes once on True->False or False->True), and ``quiet_after``, which
wakes once after that many quiet seconds with the condition still false (never again until the body
changes). Both read the clock through the ``clock`` parameter, following the azure/mcp adapters'
own ``clock=time.time`` convention, so the engine's own poll schedule stays untouched. The regex match
itself runs the same checked/bounded path as http_probe's own body pattern (regex_too_complex at add
time, bounded_search, subprocess-isolated and timed out, at poll time) — a body-matching regex is the
same risk there as here, and it gets the same guard.
"""

import hashlib
import re
import time

from watchwire_mcp.checks import bounded_search, regex_too_complex

SOURCE = "kb"
MOUNT = "kb-mcp"
MIN_POLL = 60
TOPIC = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
MAX_HEADING = 120
MAX_PATTERN = 200
MIN_QUIET_AFTER = 3600


def _check_condition(condition):
    if not isinstance(condition, dict):
        raise ValueError("kb condition must be an object")
    unknown = sorted(set(condition) - {"pattern", "since", "negate"})
    if unknown:
        raise ValueError("kb condition has unknown key(s): %s" % ", ".join(unknown))
    pattern = condition.get("pattern")
    if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_PATTERN:
        raise ValueError("kb condition pattern must be 1 to %d characters" % MAX_PATTERN)
    try:
        re.compile(pattern, re.MULTILINE)
    except re.error as exc:
        raise ValueError("kb condition pattern does not compile: %s" % exc) from exc
    if regex_too_complex(pattern):
        raise ValueError("kb condition pattern is too complex")
    since = condition.get("since")
    if since is not None and not isinstance(since, str):
        raise ValueError("kb condition since must be a string")
    negate = condition.get("negate", False)
    if not isinstance(negate, bool):
        raise ValueError("kb condition negate must be true or false")


def check_target(target):
    topic = target["topic"]
    if not isinstance(topic, str) or not TOPIC.fullmatch(topic):
        raise ValueError("kb topic must be a topic key: 1 to 200 characters of letters, digits, . _ -")
    condition = target.get("condition")
    if condition is not None:
        _check_condition(condition)
    quiet_after = target.get("quiet_after")
    if quiet_after is not None:
        if not isinstance(quiet_after, int) or isinstance(quiet_after, bool) or quiet_after < MIN_QUIET_AFTER:
            raise ValueError("kb quiet_after must be a whole number of seconds, at least %d" % MIN_QUIET_AFTER)


def _heading(body):
    for line in body.splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()[:MAX_HEADING]
    return ""


def _matches(condition, body):
    """Whether body currently satisfies condition. False when body is None (the topic is absent). The
    match itself is bounded_search's own subprocess, killed after its own timeout on a pathological
    pattern; a timed-out or failed search reads as no match, same as http_probe's own predicate."""
    if body is None:
        return False
    found, value = bounded_search(condition["pattern"], body, flags=re.MULTILINE)
    since = condition.get("since")
    truth = found and (since is None or (value or "") >= since)
    if condition.get("negate"):
        truth = not truth
    return truth


def snapshot(call, target, clock=time.time):
    """Whether the topic exists, a digest of its body, its first line, and (when asked for) whether its
    body currently matches ``condition``. ``checked_at``/``changed_at``/``quiet_fired`` carry the clock
    state advance() needs; on a fresh watch (no prior cursor) changed_at starts at this very check."""
    check_target(target)
    topic = target["topic"]
    checked_at = clock()
    answer = call("kb_get", {"topic": topic, "response_format": "json"})
    status = answer.get("status") if isinstance(answer, dict) else None
    if status == "not-found":
        body, exists, digest, heading = None, False, None, ""
    elif status == "ok" and isinstance(answer.get("body"), str):
        body = answer["body"]
        exists = True
        digest = hashlib.sha256(body.encode()).hexdigest()[:16]
        heading = _heading(body)
    else:
        raise RuntimeError("kb: topic did not read: %s" % topic)
    snap = {"topic": topic, "exists": exists, "digest": digest, "heading": heading, "closed": False,
            "checked_at": checked_at, "changed_at": checked_at, "quiet_fired": False}
    condition = target.get("condition")
    if condition is not None:
        snap["matched"] = _matches(condition, body)
    quiet_after = target.get("quiet_after")
    if quiet_after is not None:
        snap["quiet_after"] = quiet_after
    return snap


def _changed(old, new):
    return new.get("digest") != old.get("digest") or new.get("exists") != old.get("exists")


def advance(old, new):
    """Fold forward changed_at/quiet_fired: a body change resets the quiet clock; otherwise carry the
    prior changed_at and latch quiet_fired true once it has fired, so it never fires twice in one
    quiet spell."""
    new = dict(new)
    if _changed(old, new):
        new["changed_at"] = new["checked_at"]
        new["quiet_fired"] = False
        return new
    new["changed_at"] = old.get("changed_at", new["checked_at"])
    if old.get("quiet_fired"):
        new["quiet_fired"] = True
        return new
    quiet_after = new.get("quiet_after")
    if quiet_after and new.get("exists") and not new.get("matched", False):
        elapsed = new["checked_at"] - new["changed_at"]
        new["quiet_fired"] = elapsed >= quiet_after
    else:
        new["quiet_fired"] = False
    return new


def diff(old, new):
    """One line when the topic is written, edited or removed. A change to its metadata alone wakes
    nobody. Two more lines are possible when the target carries them: a condition transition (edge-
    triggered, never repeats on an unchanged truth value), and one quiet-limit wake per quiet spell."""
    topic = new["topic"]
    lines = []
    if old.get("exists") and not new.get("exists"):
        lines.append("KB topic %s removed" % topic)
    elif new.get("exists") and not old.get("exists"):
        lines.append("KB topic %s written: %s" % (topic, new.get("heading", "")))
    elif new.get("digest") != old.get("digest"):
        lines.append("KB topic %s changed: %s" % (topic, new.get("heading", "")))
    if "matched" in new:
        old_matched, new_matched = bool(old.get("matched")), bool(new.get("matched"))
        if new_matched and not old_matched:
            lines.append("KB topic %s now matches its condition" % topic)
        elif old_matched and not new_matched:
            lines.append("KB topic %s no longer matches its condition" % topic)
    quiet_after = new.get("quiet_after")
    if quiet_after and new.get("exists") and not new.get("matched", False) and not old.get("quiet_fired"):
        changed_at = old.get("changed_at", new.get("checked_at", 0))
        elapsed = new.get("checked_at", 0) - changed_at
        if elapsed >= quiet_after:
            lines.append("KB topic %s quiet for %d seconds with its condition still false" % (topic, int(elapsed)))
    return lines
