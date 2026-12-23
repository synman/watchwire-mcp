"""Stash adapter: watch one Stash (Bitbucket Server) pull request through atlassian-mcp.

Pure functions: snapshot() reads the PR once, diff() compares two snapshots. The engine owns state.
"""

SOURCE = "stash"
MOUNT = "atlassian-mcp"
MIN_POLL = 60

CLOSED_STATES = ("MERGED", "DECLINED")
ACTIVITY_WINDOW = 50


def _ref(target):
    return "%s/%s#%s" % (target["project"], target["repo"], target["pr"])


def _replies(comment, found):
    """Collect every reply under one comment: Stash nests a reply and gives it no activity row."""
    for reply in comment.get("comments") or []:
        found[str(reply["id"])] = "REPLIED by %s" % reply["author"]["displayName"]
        _replies(reply, found)


def snapshot(call, target):
    result = call("atl_stash_get_pull_request", {
        "project_key": target["project"],
        "repository_slug": target["repo"],
        "pull_request_id": str(target["pr"]),
        "activity_limit": ACTIVITY_WINDOW,
    })
    pr = result.get("pull_request") if isinstance(result, dict) else None
    if not isinstance(pr, dict):
        raise ValueError("%s: record not found: %s" % (SOURCE, _ref(target)))
    activities = (result.get("activities") or [])[-ACTIVITY_WINDOW:]
    state = pr["state"]
    replies = {}
    for act in activities:
        if isinstance(act.get("comment"), dict):
            _replies(act["comment"], replies)
    return {
        "ref": _ref(target),
        "state": state,
        "version": pr.get("version"),
        "reviewers": {r["user"]["displayName"]: r["status"] for r in pr.get("reviewers") or []},
        "activities": {str(a["id"]): "%s by %s" % (a["action"], a["user"]["displayName"])
                       for a in activities},
        "replies": replies,
        "closed": state in CLOSED_STATES,
    }


def diff(old, new):
    ref = new["ref"]
    lines = []
    for aid, text in new["activities"].items():
        if aid not in old["activities"]:
            lines.append("PR %s %s" % (ref, text))
    # A snapshot taken before replies were tracked has no "replies" key: take it as the baseline.
    if "replies" in old:
        for rid, text in new.get("replies", {}).items():
            if rid not in old["replies"]:
                lines.append("PR %s %s" % (ref, text))
    for name in sorted(new["reviewers"]):
        if name not in old["reviewers"]:
            lines.append("PR %s reviewer added: %s (%s)" % (ref, name, new["reviewers"][name]))
    for name in sorted(new["reviewers"]):
        if name in old["reviewers"] and old["reviewers"][name] != new["reviewers"][name]:
            lines.append("PR %s %s review: %s → %s"
                         % (ref, name, old["reviewers"][name], new["reviewers"][name]))
    if old["state"] != new["state"]:
        lines.append("PR %s state: %s → %s" % (ref, old["state"], new["state"]))
    return lines
