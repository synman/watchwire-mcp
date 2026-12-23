"""Watch adapter for one smoke pack: its status and the failing target urls, read through smoke-mcp."""

SOURCE = "smoke_pack"
MOUNT = "smoke-mcp"
MIN_POLL = 300
FAILING_LIMIT = 10


def snapshot(call, target):
    pack = target["pack"]
    res = call("get_pack_status", {"name": pack})
    if not isinstance(res, dict) or "status" not in res:
        raise ValueError("%s: record not found: %s" % (SOURCE, pack))
    failing = sorted(t["url"] for t in res.get("targets", []) if t.get("passed") is False)
    return {
        "ref": pack,
        "status": res["status"],
        "failed": res["failed"],
        "total": res["total"],
        "failing": failing[:FAILING_LIMIT],
        "closed": False,
    }


def diff(old, new):
    pack = new["ref"]
    if old["status"] != new["status"]:
        return ["pack %s %s → %s, %d/%d failed" % (pack, old["status"], new["status"], new["failed"], new["total"])]
    if old["failing"] != new["failing"]:
        return ["pack %s failing now: %s" % (pack, ", ".join(new["failing"]))]
    return []
