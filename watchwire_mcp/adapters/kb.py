"""Knowledge-base watch adapter: one topic, read through the kb-mcp mount.

Pure functions only. The engine owns the cursor, so snapshot and diff hold no state. A topic that does
not exist yet is a state, not an error, so an owner can wait for one to be written.

Two optional target keys ride on top of the plain body-change wake: ``condition``, an edge-triggered
regex predicate over the body (wakes once on True->False or False->True, and suppresses the plain
write/change line so a watch with a condition wakes only on its edge, its quiet line, or a removal),
and ``quiet_after``, which wakes once after that many quiet seconds with the condition still false
(never again until the body changes, and never on the same poll the body changed). Both read the clock
through the ``clock`` parameter, following the azure/mcp adapters' own ``clock=time.time`` convention, so
the engine's own poll schedule stays untouched. ``condition`` is checked at add time
(regex_too_complex) and matched at poll time with ``checks.resolved_search`` over the WHOLE body, never
truncated — a kb topic can run well past ``checks.REGEX_TEXT_MAX``, and a cut, timed-out or failed search
reads as None, an unresolved state a negated pattern can never flip into a match: a topic that cannot be
read in full is never taken as done.
"""

import hashlib
import re
import time

from watchwire_mcp.checks import regex_too_complex, resolved_search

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
    """True or False when the predicate resolved against the WHOLE body (resolved_search, not
    bounded_search, so a body past REGEX_TEXT_MAX is still read in full). None when the topic is absent,
    or the search could not be trusted: it timed out or failed. None is never flipped to True by negate —
    a topic that cannot be read is never taken as done."""
    if body is None:
        return False
    resolved, found, value = resolved_search(condition["pattern"], body, flags=re.MULTILINE)
    if not resolved:
        return None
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
    quiet spell. Also folds forward last_known_matched (the last RESOLVED truth, carried across an
    unresolved poll so a later edge still has something real to compare against) and unresolved_run
    (consecutive unresolved polls, reset to 0 the moment one resolves)."""
    new = dict(new)
    if "matched" in new:
        if new["matched"] is not None:
            new["last_known_matched"] = new["matched"]
            new["unresolved_run"] = 0
        else:
            new["last_known_matched"] = old.get("last_known_matched", old.get("matched"))
            new["unresolved_run"] = old.get("unresolved_run", 0) + 1
    if _changed(old, new):
        new["changed_at"] = new["checked_at"]
        new["quiet_fired"] = False
        return new
    new["changed_at"] = old.get("changed_at", new["checked_at"])
    if old.get("quiet_fired"):
        new["quiet_fired"] = True
        return new
    quiet_after = new.get("quiet_after")
    if quiet_after and new.get("exists") and new.get("matched", False) is False:
        elapsed = new["checked_at"] - new["changed_at"]
        new["quiet_fired"] = elapsed >= quiet_after
    else:
        new["quiet_fired"] = False
    return new


UNRESOLVED_WAKE_AFTER = 5


def diff(old, new):
    """One line when the topic is written or removed, always — those are existence transitions, not
    edits. With ``condition`` set, an in-place EDIT alone (no predicate edge) is silent: no "changed"
    line, only the edge line, the unreadable line, or the quiet line. A removal is terminal for this
    poll: it never also carries a condition edge line, even when the condition's last known truth was
    true. The edge compares the last RESOLVED truth (never lost to a run of unresolved polls in between)
    against this poll's own resolved truth; a history with no resolution at all yet reads as false for
    that comparison, so a first-ever resolution to true still edges. A run of UNRESOLVED_WAKE_AFTER
    consecutive unresolved polls wakes once, never again until one resolves, same as the process checks'
    own stayed-unread wake. One quiet-limit wake per quiet spell, never on the same poll the body itself
    changed."""
    topic = new["topic"]
    has_condition = "matched" in new
    removed = bool(old.get("exists")) and not new.get("exists")
    lines = []
    if removed:
        lines.append("KB topic %s removed" % topic)
    elif new.get("exists") and not old.get("exists"):
        lines.append("KB topic %s written: %s" % (topic, new.get("heading", "")))
    elif not has_condition and new.get("digest") != old.get("digest"):
        lines.append("KB topic %s changed: %s" % (topic, new.get("heading", "")))
    if has_condition and not removed:
        new_matched = new.get("matched")
        if new_matched is None:
            run = old.get("unresolved_run", 0) + 1
            if run == UNRESOLVED_WAKE_AFTER:
                lines.append("KB topic %s condition could not be read for %d polls in a row" % (topic, run))
        else:
            old_known = old.get("last_known_matched", old.get("matched"))
            if old_known is None:
                old_known = False
            if old_known != new_matched:
                if new_matched:
                    lines.append("KB topic %s now matches its condition" % topic)
                else:
                    lines.append("KB topic %s no longer matches its condition" % topic)
    quiet_after = new.get("quiet_after")
    if (quiet_after and new.get("exists") and new.get("matched", False) is False
            and not old.get("quiet_fired") and not _changed(old, new)):
        changed_at = old.get("changed_at", new.get("checked_at", 0))
        elapsed = new.get("checked_at", 0) - changed_at
        if elapsed >= quiet_after:
            lines.append("KB topic %s quiet for %d seconds with its condition still false" % (topic, int(elapsed)))
    return lines
