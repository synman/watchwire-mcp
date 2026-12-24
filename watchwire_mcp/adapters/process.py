"""Process watch adapter: whether a node's checked processes are down or up, read from the node's stored report.

Pure functions only. The engine owns the cursor, so snapshot and diff hold no state.
The check names come from the watch's own target; nothing else reaches a snapshot or an event.
A name absent from a fresh report is pending: it is neither down nor up.
"""

SOURCE = "process"
MOUNT = None
MIN_POLL = 60
DEFAULT_STALE_AFTER = 300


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
    down = sorted(name for name in names if report.get(name) is False)
    up = sorted(name for name in names if report.get(name) is True)
    return {"ref": node, "limit": stale_after, "stale": False, "down": down, "up": up,
            "closed": False, "kinds": kinds, **extra}


def advance(old, new):
    """The cursor the engine saves. A pending name (neither down nor up) keeps its old side, so a
    log_match, json_above, json_value or changed edge that happens while the name is pending is still remembered."""
    if old["stale"] or new["stale"]:
        return new
    down, up = set(new["down"]), set(new["up"])
    for name in new.get("kinds", {}):
        if name in down or name in up:
            continue
        if name in old["down"]:
            down.add(name)
        elif name in old["up"]:
            up.add(name)
    return dict(new, down=sorted(down), up=sorted(up))


def diff(old, new):
    """Stale and recovery lines first; while the report is fresh, down lines then up-again lines."""
    ref = new["ref"]
    limit = new["limit"]
    if new["stale"] and not old["stale"]:
        return ["Node %s report stale: no report within %s s, pusher or node is down" % (ref, limit)]
    lines = []
    if old["stale"] and not new["stale"]:
        lines.append("Node %s reporting again" % ref)
    if not new["stale"]:
        kinds = new.get("kinds", {})
        proc = lambda name: kinds.get(name) not in ("log_match", "changed", "json_above", "json_value")
        lines.extend("Process %s down on %s" % (name, ref)
                     for name in sorted(set(new["down"]) - set(old["down"])) if proc(name))
        lines.extend("Process %s up again on %s" % (name, ref)
                     for name in sorted(set(old["down"]) & set(new["up"])) if proc(name))
        lines.extend("Check %s matched on %s" % (name, ref)
                     for name in sorted(set(old["down"]) & set(new["up"])) if not proc(name)
                     and kinds[name] == "log_match")
        lines.extend("Check %s: %s on %s" % (name, new["limits"][name], ref)
                     for name in sorted(set(old["down"]) & set(new["up"]))
                     if kinds.get(name) in ("json_above", "json_value"))
        lines.extend("Check %s changed on %s" % (name, ref)
                     for name in sorted(set(old["up"]) & set(new["down"])) if not proc(name)
                     and kinds[name] == "changed")
    return lines
