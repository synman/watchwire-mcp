"""Process watch adapter: whether a node's checked processes are down or up, read from the node's stored report.

Pure functions only. The engine owns the cursor, so snapshot and diff hold no state.
The check names come from the watch's own target; nothing else reaches a snapshot or an event.
A name absent from a fresh report is pending: it is neither down nor up.
A name the pusher could not read is unread: it counts as down, and its line says it was not read.
"""

SOURCE = "process"
MOUNT = None
MIN_POLL = 60
DEFAULT_STALE_AFTER = 300
UNREAD = "unread"  # a stored report's value for a check the pusher could not read
FALSE_IS_HEALTHY = ("log_match", "json_above", "json_value")  # false makes no line for these, so neither does unread


def default_call(tool, args):
    raise RuntimeError("process: no report reader installed")


def _names(target):
    checks = target["checks"]
    if (not isinstance(checks, list) or not checks
            or not all(isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"]
                       for c in checks)):
        raise ValueError("process: bad target: checks")
    return [c["name"] for c in checks]


def _json_value_limit(check):
    """The wake text of a json_value check: "<select> <op> <value>", or "<select> <op>" for present and absent."""
    if check["op"] in ("present", "absent"):
        return "%s %s" % (check["select"], check["op"])
    value = check["value"][:64] if isinstance(check["value"], str) else check["value"]
    return "%s %s %s" % (check["select"], check["op"], value)


def snapshot(call, target):
    node = target["node"]
    names = _names(target)
    stale_after = target.get("stale_after", DEFAULT_STALE_AFTER)
    kinds = {c["name"]: c.get("kind") for c in target["checks"]}
    limits = {c["name"]: "%s above %s" % (c["key"], c["value"]) for c in target["checks"]
              if c.get("kind") == "json_above"}
    limits.update({c["name"]: _json_value_limit(c) for c in target["checks"]
                   if c.get("kind") == "json_value"})
    extra = {"limits": limits} if limits else {}
    answer = call("report", {"node": node})
    if answer is None or answer["age"] > stale_after:
        return {"ref": node, "limit": stale_after, "stale": True, "down": [], "up": [],
                "closed": False, "kinds": kinds, **extra}
    report = answer["report"]
    unread = sorted(name for name in names if report.get(name) == UNREAD and kinds[name] not in FALSE_IS_HEALTHY)
    down = sorted(name for name in names if report.get(name) is False or report.get(name) == UNREAD)
    up = sorted(name for name in names if report.get(name) is True)
    return {"ref": node, "limit": stale_after, "stale": False, "down": down, "up": up,
            "closed": False, "kinds": kinds, **({"unread": unread} if unread else {}), **extra}


def _known_down(snap):
    """The names a read found down. An unread name is in down too, but no read says so."""
    return set(snap["down"]) - set(snap.get("unread", ()))


def advance(old, new):
    """The cursor the engine saves. A pending name (neither down nor up) keeps its old side, so a
    log_match, json_above, json_value or changed edge that happens while the name is pending is still remembered.
    A name a read found down stays known as down while it is unread, so it wakes nobody twice."""
    if old["stale"] or new["stale"]:
        return new
    down, up = set(new["down"]), set(new["up"])
    unread = set(new.get("unread", ())) - _known_down(old)
    for name in new.get("kinds", {}):
        if name in down or name in up:
            continue
        if name in old["down"]:
            down.add(name)
            if name in old.get("unread", ()):
                unread.add(name)
        elif name in old["up"]:
            up.add(name)
    saved = dict(new, down=sorted(down), up=sorted(up))
    saved.pop("unread", None)
    return dict(saved, unread=sorted(unread)) if unread else saved


def _lines(old, new):
    """(lines about the reading, lines about the checks): the first say what could be read, the second what
    a read found."""
    ref = new["ref"]
    limit = new["limit"]
    if new["stale"] and not old["stale"]:
        return ["Node %s report stale: no report within %s s, pusher or node is down" % (ref, limit)], []
    if new["stale"]:
        return [], []
    kinds = new.get("kinds", {})
    proc = lambda name: kinds.get(name) not in ("log_match", "changed", "json_above", "json_value")
    old_unread, unread = set(old.get("unread", ())), set(new.get("unread", ()))
    went_down = _known_down(new) - _known_down(old)
    came_up = set(old["down"]) & set(new["up"])
    reading = ["Node %s reporting again" % ref] if old["stale"] else []
    reading.extend("Check %s could not be read on %s, it may be up or down" % (name, ref)
                   for name in sorted(unread - set(old["down"])))
    reading.extend("Check %s reads true again on %s" % (name, ref) for name in sorted(came_up & old_unread))
    found = ["Process %s down on %s" % (name, ref) for name in sorted(went_down) if proc(name)]
    found.extend("Process %s up again on %s" % (name, ref) for name in sorted(came_up - old_unread) if proc(name))
    found.extend("Check %s matched on %s" % (name, ref)
                 for name in sorted(came_up) if kinds.get(name) == "log_match")
    found.extend("Check %s: %s on %s" % (name, new["limits"][name], ref)
                 for name in sorted(came_up) if kinds.get(name) in ("json_above", "json_value"))
    found.extend("Check %s changed on %s" % (name, ref)
                 for name in sorted(went_down & (set(old["up"]) | old_unread)) if kinds.get(name) == "changed")
    return reading, found


def diff(old, new):
    """Lines about the reading first: stale, reporting again, could not be read, reads true again. Then, while
    the report is fresh, down lines, up-again lines and the matched, limit and changed lines."""
    reading, found = _lines(old, new)
    return reading + found


def reading_only(old, new):
    """True when every line of diff is about the reading and none about a check. Such a wake never ends a
    once watch: what it waits for has not been seen."""
    reading, found = _lines(old, new)
    return bool(reading) and not found
