"""ServiceNow watch adapter: one record, read through the snow-mcp table_query tool.

A target may name `fields`, a list of field names. Such a watch wakes only when one of those
fields changes. Without `fields` it wakes only on a state, priority or assignee change. A bare
update, such as a work note or a system touch, wakes nothing.
"""

import re

SOURCE = "servicenow"
MOUNT = "snow-mcp"
MIN_POLL = 60

FIELDS = "number,state,active,priority,assigned_to,sys_updated_on,sys_updated_by"
DIFF_FIELDS = ("state", "priority", "assigned_to")
FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,79}")
MAX_FIELDS = 10


SYS_ID = re.compile(r"[0-9a-f]{32}")
TABLE_NAME = re.compile(r"[a-z][a-z0-9_]{0,79}")


def check_target(target):
    """Refuse a table that is not a table name, a sys_id that is not 32 lower-case hex characters, so
    no encoded-query text reaches table_query, and a `fields` value that is not 1 to 10 distinct
    ServiceNow field names."""
    table, sys_id = target["table"], target["sys_id"]
    if not isinstance(table, str) or not TABLE_NAME.fullmatch(table):
        raise ValueError("table must be a ServiceNow table name")
    if not isinstance(sys_id, str) or not SYS_ID.fullmatch(sys_id):
        raise ValueError("sys_id must be 32 lower-case hex characters")
    if "fields" not in target:
        return
    fields = target["fields"]
    if not isinstance(fields, list) or not 1 <= len(fields) <= MAX_FIELDS:
        raise ValueError("fields must be a list of 1 to %d field names" % MAX_FIELDS)
    for name in fields:
        if not isinstance(name, str) or not FIELD_NAME.fullmatch(name):
            raise ValueError("fields: not a field name: %r" % (name,))
    if len(set(fields)) != len(fields):
        raise ValueError("fields: a name appears twice")


def _value(v):
    """A field is a plain string or a dict carrying display_value; keep the display value."""
    if isinstance(v, dict):
        return v.get("display_value")
    return v


def snapshot(call, target):
    """The watched record's state now. Raises ValueError when the read finds no record."""
    watched = target.get("fields")
    fields = FIELDS + "".join("," + f for f in watched or ())
    args = {"table": target["table"], "query": "sys_id=" + target["sys_id"],
            "fields": fields, "limit": 1}
    rows = (call("table_query", args) or {}).get("result") or []
    if not rows:
        raise ValueError("%s: record not found: %s" % (SOURCE, target))
    row = rows[0]
    snap = {
        "number": _value(row.get("number")),
        "state": _value(row.get("state")),
        "priority": _value(row.get("priority")),
        "assigned_to": _value(row.get("assigned_to")),
        "updated": _value(row.get("sys_updated_on")),
        "by": _value(row.get("sys_updated_by")),
        "closed": _value(row.get("active")) == "false",
    }
    if watched:
        snap["watched"] = {f: _value(row.get(f)) for f in watched}
    return snap


def diff(old, new):
    """One line per change. A watch with `fields`: one line per watched field that changed.
    Otherwise each state, priority or assignee change."""
    if "watched" in new:
        before = old.get("watched") or {}
        return ["%s %s: %s → %s" % (new["number"], f, before.get(f), v)
                for f, v in new["watched"].items() if before.get(f) != v]
    return ["%s %s: %s → %s" % (new["number"], field, old.get(field), new.get(field))
            for field in DIFF_FIELDS if old.get(field) != new.get(field)]
