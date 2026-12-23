"""Venafi certificate watch adapter: one certificate, read through the venafi-mcp mount.

Pure functions only. The engine owns the cursor, so snapshot and diff hold no state.
"""

SOURCE = "venafi_certificate"
MOUNT = "venafi-mcp"
MIN_POLL = 900

WARN_DAYS = 30


def snapshot(call, target):
    """The certificate's watched state after one find: name, validity end, vault version and expiry flags."""
    query, cert_id = target["query"], target["id"]
    warn_days = target.get("warn_days", WARN_DAYS)
    result = call("venafi_find_certificates", {"params": {"query": query, "response_format": "json"}})
    rows = result["data"]["rows"] if "data" in result else result["rows"]
    row = next((r for r in rows if r["id"] == cert_id), None)
    if row is None:
        raise ValueError("venafi_certificate: record not found: %s" % cert_id)
    expired = row["isExpired"]
    return {
        "ref": row["name"],
        "name": row["name"],
        "valid_to": row["validTo"],
        "vault": row["currentVaultId"],
        "expired": expired,
        "near": row["daysToExpire"] <= warn_days and not expired,
        "warn_days": warn_days,
        "closed": False,
    }


def diff(old, new):
    """One line per change: a renewal (the vault moved) or else a validity move, then near and expired turning on."""
    name = new["ref"]
    lines = []
    if old["vault"] != new["vault"]:
        lines.append("%s renewed, valid to %s" % (name, new["valid_to"]))
    elif old["valid_to"] != new["valid_to"]:
        lines.append("%s valid to: %s → %s" % (name, old["valid_to"], new["valid_to"]))
    if new["near"] and not old["near"]:
        lines.append("%s expires within %d days (%s)" % (name, new["warn_days"], new["valid_to"]))
    if new["expired"] and not old["expired"]:
        lines.append("%s expired" % name)
    return lines
