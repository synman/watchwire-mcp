"""Jira watch adapter: one issue, read through the atlassian-mcp mount.

Pure functions only. The engine owns the cursor, so snapshot and diff hold no state.
"""

from watchwire_mcp.adapters import SignInFailed

SOURCE = "jira"
MOUNT = "atlassian-mcp"
MIN_POLL = 60

FIELDS = "summary,status,assignee,updated,comment"
COMMENT_CAP = 50


def snapshot(call, target):
    """The issue's watched state after one read: updated, status, assignee, the last comments and closed."""
    key = target["key"]
    result = call("atl_jira_get_issue", {"issue_key": key, "fields": FIELDS})
    issue = result.get("issue") if isinstance(result, dict) else None
    if not isinstance(issue, dict):
        # A dead token reads as a missing issue, so ask the server how its sign-in stands.
        state = call("atl_readiness", {})
        jira = state.get("components", {}).get("jira", {}) if isinstance(state, dict) else {}
        if jira.get("classification") == "authentication_failed":
            raise SignInFailed("jira: sign-in failed")
        raise ValueError("jira: record not found: %s" % key)
    fields = issue["fields"]
    assignee = fields.get("assignee")
    comments = fields["comment"]["comments"][-COMMENT_CAP:]
    return {
        "key": key,
        "updated": fields["updated"],
        "status": fields["status"]["name"],
        "assignee": assignee["displayName"] if assignee else None,
        "comments": {str(c["id"]): "%s at %s" % (c["author"]["displayName"], c["created"]) for c in comments},
        "closed": fields["status"]["statusCategory"]["key"] == "done",
    }


def diff(old, new):
    """One line per change: each new comment and each status or assignee move. A bare update wakes nothing."""
    key = new["key"]
    lines = []
    for cid, who in new["comments"].items():
        if cid not in old["comments"]:
            lines.append("%s comment by %s" % (key, who))
    for field in ("status", "assignee"):
        if old[field] != new[field]:
            lines.append("%s %s: %s → %s" % (key, field, old[field], new[field]))
    return lines
