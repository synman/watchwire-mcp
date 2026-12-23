"""aem_pipeline: watch one AEM Cloud Manager pipeline's latest run, read through aem-cloud-mcp.

A pipeline has no end: each run is one execution and a new run may start at any time, so the
snapshot never closes.
"""

SOURCE = "aem_pipeline"
MOUNT = "aem-cloud-mcp"
MIN_POLL = 60
TOOL = "aemc_pipeline_watch"
FAILED_STATES = ("FAILED", "ERROR")


def _failed_step(steps):
    """The action of the first step that failed or errored, else None."""
    for step in steps or []:
        if step.get("status") in FAILED_STATES:
            return step.get("action")
    return None


def snapshot(call, target):
    """The pipeline's latest run: its execution, status, trigger and first failed step."""
    rec = call(TOOL, {"program_id": target["program"], "pipeline_id": target["pipeline"], "wait_seconds": 0})
    if not isinstance(rec, dict) or "execution_id" not in rec:
        raise ValueError("%s: record not found: %s" % (SOURCE, target))
    return {
        "ref": target["pipeline"],
        "execution": rec["execution_id"],
        "status": rec["status"],
        "trigger": rec["trigger"],
        "failed_step": _failed_step(rec.get("steps")),
        "closed": False,
    }


def diff(old, new):
    """One line when the latest run changed, or when its status changed."""
    pipe = new["ref"]
    if old["execution"] != new["execution"]:
        return ["pipeline %s run %s started (%s), %s" % (pipe, new["execution"], new["trigger"], new["status"])]
    if old["status"] != new["status"]:
        line = "pipeline %s run %s: %s → %s" % (pipe, new["execution"], old["status"], new["status"])
        if new["failed_step"] is not None:
            line += " at step %s" % new["failed_step"]
        return [line]
    return []
