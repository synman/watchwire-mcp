"""snow_approvals: watch the ServiceNow approvals waiting on the operator, read through snow-mcp.

The watched thing is a queue, not one record, so the snapshot never closes.
"""

SOURCE = "snow_approvals"
MOUNT = "snow-mcp"
MIN_POLL = 60
TOOL = "snow_my_approvals"
WAITING = "Requested"


def _document(row):
    """The display name of the record being approved, falling back to the sys_id so a change is never dropped."""
    for key in ("document_id", "sysapproval"):
        ref = row.get(key)
        if isinstance(ref, dict) and ref.get("display_value"):
            return ref["display_value"]
    return row.get("sys_id", "")


def snapshot(call, target):
    """sys_id -> document for every direct approval still in the Requested state. A row delegated to the
    operator (via not "direct") is not counted, since the approval-list contract counts direct approvals only.
    Two identical reads, union of their Requested rows: one read once omitted a row still waiting."""
    args = {"limit": 50}
    if target.get("type"):
        args["type"] = target["type"]
    pending = {}
    for _ in range(2):
        rows = call(TOOL, args)["result"]
        pending.update({r["sys_id"]: _document(r) for r in rows
                        if r.get("state") == WAITING and (r.get("via") or "direct") == "direct"})
    return {"pending": pending, "closed": False}


def diff(old, new):
    """One line per approval that started waiting, then one per approval that stopped."""
    old_p, new_p = old.get("pending", {}), new.get("pending", {})
    lines = ["approval waiting: %s" % new_p[k] for k in sorted(new_p) if k not in old_p]
    lines += ["approval no longer waiting: %s" % old_p[k] for k in sorted(old_p) if k not in new_p]
    return lines
