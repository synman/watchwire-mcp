"""What a watch sees right now: one read of its source, shown to the caller and never saved as its cursor."""

import logging
import concurrent.futures
import json
import threading
import time

from watchwire_mcp.digest import mask, mask_all

log = logging.getLogger(__name__)

WAIT_SECONDS = 8      # a slower read answers "still reading" and is there for the next look
REUSE_SECONDS = 60    # a second look inside this time gets the same answer, so looking is no faster than polling
VALUE_CHARS = 1500
CHAT_HOURS = 24
CHAT_MESSAGES = 20
READERS = 4

_POOL = concurrent.futures.ThreadPoolExecutor(READERS, "watchwire-reading")
_LOCK = threading.Lock()
_HELD = {}  # (source, target as JSON) -> (when the read started, the read)


def _cut(text):
    return text if len(text) <= VALUE_CHARS else text[:VALUE_CHARS] + " [cut: %d more characters]" % (
        len(text) - VALUE_CHARS)


def _chat(target, now):
    """The wake lines this chat watch would have given over the last CHAT_HOURS."""
    from watchwire_mcp import mcpcall, watch
    cfg = {key: target[key] for key in watch.KEYS if key in target}
    cfg.update(id=target["id"], last_seen_ms=(now - CHAT_HOURS * 3600) * 1000,
               max_messages=min(target.get("max_messages", CHAT_MESSAGES), CHAT_MESSAGES))
    chats = watch.options({"chats": {"now": cfg}, "operator_ids": target.get("operator_ids", [])})
    try:
        lines = watch.poll_once(mcpcall.client_for("az-teams-mcp"), chats, gap=0, recent={})
    except Exception:
        mcpcall.forget("az-teams-mcp")
        raise
    shown = [mask(line) for line in lines if line.startswith(("NEW ", "MEMBER "))]
    return {"value": _cut("\n".join(shown)), "notes": [
        "%d messages of the last %d hours would have woken you" % (len(shown), CHAT_HOURS)]}


def _background(adapter, target):
    """A source that answers from its last finished run: run it here when it is due, then take its answer."""
    from watchwire_mcp import watch
    call = watch.watch_call(adapter)
    try:
        adapter.snapshot(call, target, start=lambda run, *args: run(*args))
        return adapter.snapshot(call, target, start=lambda run, *args: run(*args))
    except adapter.Throttled as exc:
        with adapter._LOCK:  # the poller must still meet the 429 and stop the watch
            adapter._STATE[adapter._key(target)]["throttled"] = str(exc)
        raise


def _read(source, target, now):
    if source == "chat":
        return _chat(target, now)
    from watchwire_mcp import engine, watch
    adapter = engine.load(source)
    when = {}
    if source in ("azure", "mcp"):
        snap = _background(adapter, target)
        with adapter._LOCK:
            state = dict(adapter._STATE[adapter._key(target)])
        if not snap["ready"]:
            error = state.get("throttled") or state.get("error")
            return {"error": mask_all(error)} if error else {"pending": True}
        when = {"read_at": state["read_at"]}  # the value is the last good run's, up to an interval old
    else:
        snap = adapter.snapshot(watch.watch_call(adapter), target)
    notes = []
    if snap.get("closed"):
        notes.append("This record is closed already, so the watch ends on its first read.")
    if snap.get("holds") is True:
        notes.append("Your condition is true already. The watch wakes you when that changes, not for the state it "
                     "is in now.")
    shown = {key: value for key, value in snap.items()
             if value is not None and key not in ("closed", "digest", "ready", "failing")}
    return {"value": _cut(mask_all(json.dumps(shown, sort_keys=True, ensure_ascii=False))), "notes": notes, **when}


def look(source, target, clock=time.time, wait=WAIT_SECONDS):
    """{read_at, and value with notes, or error, or pending}. Never raises: a source that cannot be read says so."""
    now = int(clock())
    key = (source, json.dumps(target, sort_keys=True))
    with _LOCK:
        for old in [k for k, (at, read) in _HELD.items() if now - at >= REUSE_SECONDS and read.done()]:
            del _HELD[old]
        if key not in _HELD:
            _HELD[key] = (now, _POOL.submit(_read, source, target, now))
        at, read = _HELD[key]
    try:
        found = read.result(timeout=wait)
    except concurrent.futures.TimeoutError as exc:
        log.debug("%s failed %s", "look", type(exc).__name__)
        found = {"pending": True} if not read.done() else {"error": "TimeoutError"}
    except Exception as exc:
        log.warning("reading failed: source=%s error=%s", source, type(exc).__name__)
        found = {"error": mask_all(" ".join(("%s: %s" % (type(exc).__name__, exc)).split())[:200])}
    if found.get("pending"):
        found = {"pending": "still reading; ask again with watch_now in a minute"}
    return {"read_at": at, **found}
