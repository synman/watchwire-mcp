"""Knowledge-base watch adapter: one topic, read through the kb-mcp mount.

Pure functions only. The engine owns the cursor, so snapshot and diff hold no state. A topic that does
not exist yet is a state, not an error, so an owner can wait for one to be written.
"""

import hashlib
import re

SOURCE = "kb"
MOUNT = "kb-mcp"
MIN_POLL = 60
TOPIC = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
MAX_HEADING = 120


def check_target(target):
    topic = target["topic"]
    if not isinstance(topic, str) or not TOPIC.fullmatch(topic):
        raise ValueError("kb topic must be a topic key: 1 to 200 characters of letters, digits, . _ -")


def _heading(body):
    for line in body.splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()[:MAX_HEADING]
    return ""


def snapshot(call, target):
    """Whether the topic exists, a digest of its body and its first line."""
    check_target(target)
    topic = target["topic"]
    answer = call("kb_get", {"topic": topic, "response_format": "json"})
    status = answer.get("status") if isinstance(answer, dict) else None
    if status == "not-found":
        return {"topic": topic, "exists": False, "digest": None, "heading": "", "closed": False}
    if status != "ok" or not isinstance(answer.get("body"), str):
        raise RuntimeError("kb: topic did not read: %s" % topic)
    body = answer["body"]
    return {"topic": topic, "exists": True, "digest": hashlib.sha256(body.encode()).hexdigest()[:16],
            "heading": _heading(body), "closed": False}


def diff(old, new):
    """One line when the topic is written, edited or removed. A change to its metadata alone wakes nobody."""
    topic = new["topic"]
    if old["exists"] and not new["exists"]:
        return ["KB topic %s removed" % topic]
    if new["exists"] and not old["exists"]:
        return ["KB topic %s written: %s" % (topic, new["heading"])]
    if new["digest"] != old["digest"]:
        return ["KB topic %s changed: %s" % (topic, new["heading"])]
    return []
