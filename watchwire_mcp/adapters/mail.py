"""mail: wake on each new message a mailbox search finds, read through the server WATCHWIRE_MAIL_MCP names.

The watched thing is a search, not one record, so the snapshot never closes. A wake names the sender,
the subject and the time. It never carries the body: anyone can send mail, and a wake is read by an agent.
"""
import re
from datetime import datetime, timedelta

from watchwire_mcp import config

SOURCE = "mail"
MOUNT = config.mail_mount()
# A mail provider throttles a mailbox that is searched every minute.
MIN_POLL = 300
COUNT = 100
TEXT_MAX = 200
ADDRESS = re.compile(r"[^\s@\"\\]{1,64}@[A-Za-z0-9.-]{1,190}")
SENDER_CHARS = 80
SUBJECT_CHARS = 160
# The search index can show a message after a newer one, so a message this much older than the newest
# one already read still counts as new.
LATE = timedelta(minutes=15)
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def check_target(target):
    """Refuse a query, subject or mailbox the mail search could not run. Raises ValueError."""
    for key in ("query", "subject"):
        if key not in target:
            continue
        value = target[key]
        if not isinstance(value, str) or not value.strip() or len(value) > TEXT_MAX or not value.isprintable():
            raise ValueError("mail %s must be 1 to %d printable characters on one line" % (key, TEXT_MAX))
    if '"' in target["query"]:
        raise ValueError("mail query may not hold a double quote")
    if "mailbox" in target and not (isinstance(target["mailbox"], str) and ADDRESS.fullmatch(target["mailbox"])):
        raise ValueError("mail mailbox must be one mail address")


def _messages(call, tool, args, mailbox):
    """The messages of one read. A server that knows one mailbox only drops the unknown argument and reads
    its own, so a named mailbox counts only when the answer names it too."""
    out = call(tool, {**args, "mailbox": mailbox} if mailbox else args)
    if not isinstance(out, dict) or not isinstance(out.get("messages"), list):
        raise RuntimeError("%s gave no message list" % tool)
    if mailbox and str(out.get("mailbox")).lower() != mailbox.lower():
        raise ValueError("this instance's mail server cannot choose a mailbox: leave mailbox out")
    return out["messages"]


def _row(message):
    """[received, sender, subject]. It names a message across reads: the id changes when mail is moved."""
    who = (message.get("From") or {}).get("EmailAddress") or {}
    return [message["ReceivedDateTime"],
            (who.get("Name") or who.get("Address") or "unknown sender")[:SENDER_CHARS],
            (message.get("Subject") or "(no subject)")[:SUBJECT_CHARS]]


def _since(newest):
    """The oldest time that can still be new once newest has been read; "" when nothing has."""
    return (datetime.strptime(newest, STAMP) - LATE).strftime(STAMP) if newest else ""


def snapshot(call, target):
    """The newest COUNT messages the search finds in any folder, without unsent drafts."""
    mailbox = target.get("mailbox")
    found = _messages(call, "mail_search", {"query": target["query"], "count": COUNT}, mailbox)
    full = min(m["ReceivedDateTime"] for m in found) if len(found) >= COUNT else None
    if found:
        drafts = {m["Id"] for m in _messages(call, "mail_list", {"folder": "Drafts", "count": COUNT}, mailbox)}
        found = [m for m in found if m["Id"] not in drafts]
    wanted = target.get("subject", "").lower()
    rows = sorted(_row(m) for m in found if wanted in (m.get("Subject") or "").lower())
    # newest covers every message read, not only the wanted ones, so "full" speaks of the last read.
    newest = max((m["ReceivedDateTime"] for m in found), default="")
    return {"newest": newest, "mail": rows, "full": full, "closed": False}


def advance(old, new):
    """The cursor the engine saves: newest never moves back, and only rows that could still be taken for
    new are kept, so moving or deleting mail wakes nobody."""
    newest = max(old["newest"], new["newest"])
    rows = {tuple(r) for r in old["mail"] + new["mail"] if r[0] >= _since(newest)}
    return {"newest": newest, "mail": [list(r) for r in sorted(rows)], "full": None, "closed": False}


def diff(old, new):
    """One line per new message, oldest first, after a line when the read was too short to reach back."""
    lines = []
    if new["full"] and old["newest"] and new["full"] > old["newest"]:
        lines.append("Mail search full: over %d messages since the last read, older ones may be missed" % COUNT)
    seen, since = {tuple(r) for r in old["mail"]}, _since(old["newest"])
    for row in new["mail"]:
        if row[0] >= since and tuple(row) not in seen:
            lines.append("Mail from %s at %s: %s" % (row[1], row[0], row[2]))
    return lines
