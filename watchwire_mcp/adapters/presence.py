"""Presence watch adapter: whether one guest is in a Teams meeting call, read through az-meetings-mcp.

Pure functions only. The engine owns the cursor, so snapshot and diff hold no state.
Only guest.in_call is read from the answer; nothing else from it reaches a snapshot or an event.
"""
import time

SOURCE = "presence"
MOUNT = "az-meetings-mcp"
MIN_POLL = 300
CONFIRM_SECONDS = 30


def _read(call, chat_id, guest):
    answer = call("meeting_captions", {"chatId": chat_id, "guestName": guest,
                                       "sinceSeq": 1000000000, "limit": 1})
    record = answer.get("guest") if isinstance(answer, dict) else None
    if not isinstance(record, dict):
        raise ValueError("presence: record not found: %s" % chat_id)
    in_call = record.get("in_call")
    if not isinstance(in_call, bool):
        raise ValueError("presence: guest status unreadable: %s" % guest)
    return in_call


def snapshot(call, target):
    """The guest's call state. A first read of not-in-call is confirmed once after CONFIRM_SECONDS."""
    chat_id = target["chat_id"]
    guest = target["guest"]
    in_call = _read(call, chat_id, guest)
    if not in_call:
        time.sleep(CONFIRM_SECONDS)
        in_call = _read(call, chat_id, guest)
    return {"ref": chat_id, "guest": guest, "in_call": in_call, "closed": False}


def diff(old, new):
    """One line when the guest leaves the call or comes back into it; nothing otherwise."""
    ref = new["ref"]
    guest = new["guest"]
    if old["in_call"] and not new["in_call"]:
        return ["Guest out: %s not in %s, rejoin on the channel key" % (guest, ref)]
    if not old["in_call"] and new["in_call"]:
        return ["Guest back in: %s in %s" % (guest, ref)]
    return []
