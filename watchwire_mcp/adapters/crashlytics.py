"""Crashlytics top-issues watch adapter. Reads one app's top issues through the firebase-mcp mount."""
import re

SOURCE = "crashlytics"
MOUNT = "firebase-mcp"
MIN_POLL = 900

_ISSUE = re.compile(r"^\s*issue:\s*$", re.M)
_ID = re.compile(r"^\s*id:\s*(\S+)\s*$", re.M)
_TITLE = re.compile(r"^\s*title:\s*(.+?)\s*$", re.M)


def snapshot(call, target):
    project, app = target["project"], target["app"]
    reply = call("crashlytics_get_report", {"project": project, "appId": app,
                                            "report": "topIssues", "pageSize": 20})
    if not isinstance(reply, str):
        raise ValueError("crashlytics: record not found: %s" % (target,))
    issues = {}
    for block in _ISSUE.split(reply)[1:]:
        wid, title = _ID.search(block), _TITLE.search(block)
        if wid and title:
            issues[wid.group(1)] = title.group(1)
    if not issues:
        raise ValueError("crashlytics: no issues parsed")
    return {"ref": app, "issues": issues, "closed": False}


def diff(old, new):
    return ["new top issue on %s: %s (%s)" % (new["ref"], title, wid)
            for wid, title in new["issues"].items() if wid not in old["issues"]]
