"""akamai_activation: watch the latest activations of one Akamai property, read through akamai-mcp.

The watched thing is the property's recent activation list. Each activation is tracked by its id,
so a newly started activation and a status change both give one line.
"""

SOURCE = "akamai_activation"
MOUNT = "akamai-mcp"
MIN_POLL = 60
TOOL = "papi_list_activations"
LIMIT = 10


def snapshot(call, target):
    """activation id -> version, network and status for the latest activations of the property."""
    prop, network = target["property"], target["network"]
    result = call(TOOL, {"property_id": prop, "network": network, "limit": LIMIT})
    activations = result.get("activations") if isinstance(result, dict) else None
    if not isinstance(activations, dict) or not isinstance(activations.get("items"), list):
        raise ValueError("akamai_activation: record not found: %s" % (target,))
    acts = {
        a["activationId"]: {"v": a["propertyVersion"], "net": a["network"], "status": a["status"]}
        for a in activations["items"]
    }
    return {"ref": prop, "activations": acts, "closed": False}


def diff(old, new):
    """One line per activation that appeared, then one per activation whose status changed."""
    prop = new["ref"]
    old_a, new_a = old.get("activations", {}), new["activations"]
    lines = []
    for aid in sorted(new_a):
        a = new_a[aid]
        if aid not in old_a:
            lines.append("%s v%s to %s: %s (activation %s)" % (prop, a["v"], a["net"], a["status"], aid))
        elif old_a[aid]["status"] != a["status"]:
            lines.append("%s activation %s v%s %s: %s → %s"
                         % (prop, aid, a["v"], a["net"], old_a[aid]["status"], a["status"]))
    return lines
