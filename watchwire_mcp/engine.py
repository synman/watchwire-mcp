"""Generic watch engine: poll adapter-served watches and report what changed since the last poll.

Pure logic. The caller supplies the clock, the per-watch last-poll times and the call factory,
and it prints the lines and saves the cursors this module returns.
"""
import logging
import base64, importlib, json, re, urllib.error

from watchwire_mcp.adapters import SignInFailed

log = logging.getLogger(__name__)

SOURCE_NAME = re.compile(r"[a-z][a-z0-9_]*")
HTTP_429_TEXT = re.compile(r"(?i)\b(http|status(?:_?code)?|error|code|httperror)(\s+code)?[\s:=]{1,3}429\b|\bhttp/\d(?:\.\d)?\s+429\b|\brate.?limit(?:ed)?(?:\s+(?:exceeded|reached|hit))?\W{0,3}429\b(?!\s*(?:s\b|sec|second|ms\b|min))|\banswered\s+429\b|\b429\s+(?:too many|rate.?limit)|too many requests")


SIGN_IN_RETRY_SECONDS = 900  # a dead token tried every minute can get the account locked
TOLD_SIGN_IN = -1  # in fails: the owner has been told about this sign-in failure


class BadSource(ImportError):
    """A source name that is not a plain adapter name, so there is no module to load."""


def encode(obj):
    """A cursor payload as URL-safe base64 of compact JSON: no whitespace, so it fits one line."""
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode(s):
    """The payload encode() made. Raises ValueError when s is not one."""
    return json.loads(base64.urlsafe_b64decode(s.encode()).decode())


def is_429(e):
    """True for an HTTP 429, or an error whose text names 429 as a status or code. A ValueError is
    never a 429: an adapter's record-not-found text can hold a 429 inside an id."""
    if isinstance(e, urllib.error.HTTPError) and e.code == 429:
        return True
    if isinstance(e, ValueError):
        return False
    return bool(HTTP_429_TEXT.search(str(e)))


def load(source):
    """The adapter module for a source. Raises BadSource (an ImportError) when the name is not a plain
    adapter name; any other ImportError is the adapter's own import failing."""
    if not isinstance(source, str) or not SOURCE_NAME.fullmatch(source):
        raise BadSource("bad source name")
    return importlib.import_module("watchwire_mcp.adapters." + source)


def _cursor_line(wid, payload):
    return "CURSOR %s %s" % (wid, encode(payload))


def _flat(text):
    """text on one line: every run of whitespace, newlines included, becomes one space."""
    return " ".join(str(text).split())


def _closed_line(adapter, wid, src, snap):
    """The CLOSED line. An adapter with closed_note(snap) says why; any other says "record closed"."""
    note = getattr(adapter, "closed_note", None)
    return "CLOSED %s src=%s :: %s; watch ended" % (wid, src, _flat(note(snap) if note else "record closed"))


def _never(e):
    return False


def _failure(wid, w, e, transient, fails):
    """What one failed watch gives this round: (lines, cursors). fails is updated in place."""
    src = w.get("source", "?") if isinstance(w, dict) else "?"
    old = w.get("cursor") if isinstance(w, dict) else None
    if is_429(e):
        return (["STOPPED %s src=%s :: rate limited (429), not retried" % (wid, src)],
                [_cursor_line(wid, {"cursor": old, "stopped": "429"})])
    if isinstance(e, SignInFailed):
        if fails.get(wid) == TOLD_SIGN_IN:
            return [], []
        fails[wid] = TOLD_SIGN_IN
        # "health" keeps a once watch open: the line is about the reading, not the record.
        return (["NEW %s src=%s :: sign-in failed: the watch is held and tries again every %d minutes, "
                 "so do not add it again" % (wid, src, SIGN_IN_RETRY_SECONDS // 60)],
                [_cursor_line(wid, {"cursor": old, "health": True})])
    if transient(e):
        return [], []
    fails[wid] = max(fails.get(wid, 0), 0) + 1
    if fails[wid] < 3:
        return [], []
    msg = _flat("%s: %s" % (type(e).__name__, str(e)[:200]))
    return (["STOPPED %s src=%s :: failed 3 times: %s" % (wid, src, msg)],
            [_cursor_line(wid, {"cursor": old, "stopped": "error"})])


def _poll_one(wid, w, get_call, now, last, fails):
    """One live watch's (lines, cursors) for this round. Any exception propagates to poll_watches."""
    src, old = w["source"], w.get("cursor")
    try:
        adapter = load(src)
    except BadSource as exc:
        log.debug("%s skipped %s", "_poll_one", type(exc).__name__)
        adapter = None
    except ModuleNotFoundError as e:
        log.debug("%s skipped %s", "_poll_one", type(e).__name__)
        if e.name != "watchwire_mcp.adapters." + src:
            raise
        adapter = None
    gap = max(getattr(adapter, "MIN_POLL", 0), 60)
    if hasattr(adapter, "poll_gap"):
        gap = max(gap, adapter.poll_gap(w["target"]))
    if last.get(wid) is not None and now - last[wid] < gap:
        return [], []
    if w.get("expires") is not None and now >= w["expires"]:
        return (["EXPIRED %s src=%s :: watch ended at its end time" % (wid, src)],
                [_cursor_line(wid, {"cursor": old, "closed": True})])
    if adapter is None:
        return (["STOPPED %s src=%s :: unknown source" % (wid, src)],
                [_cursor_line(wid, {"cursor": old, "stopped": "unknown source"})])
    last[wid] = now
    snap = adapter.snapshot(get_call(adapter), w["target"])
    fails.pop(wid, None)
    if old is None:
        if snap.get("closed"):
            return ([_closed_line(adapter, wid, src, snap)],
                    [_cursor_line(wid, {"cursor": snap, "closed": True})])
        return [], [_cursor_line(wid, {"cursor": snap})]
    events = adapter.diff(old, snap)
    newly_closed = bool(snap.get("closed")) and not old.get("closed")
    lines = []
    if newly_closed:
        lines.append(_closed_line(adapter, wid, src, snap))
    lines.extend("NEW %s src=%s :: %s" % (wid, src, _flat(ev)) for ev in events)
    advance = getattr(adapter, "advance", None)
    cursor = advance(old, snap) if advance else snap
    cursors = []
    if events or newly_closed or (advance and cursor != old):
        payload = {"cursor": cursor, "closed": bool(snap.get("closed"))}
        # Only a true-or-false mark tells of the reading. A smoke pack's "failing" is its list of failing urls.
        reading_only = getattr(adapter, "reading_only", None)
        if reading_only(old, snap) if reading_only else len(events) == 1 and any(
                isinstance(snap.get(k), bool) and snap[k] != bool(old.get(k)) for k in ("failing", "stale")):
            payload["health"] = True  # the lines say the reading broke or came back, not that the target moved
        cursors.append(_cursor_line(wid, payload))
    return lines, cursors


def poll_watches(watches, get_call, now, last, owner=None, transient=None, fails=None):
    """Poll each live watch once and return (lines, cursors). Never raises: every exception is
    contained to its own watch.

    watches: the state file's "watches" dict. get_call(adapter) gives the call the adapter reads
    through. last: watch id -> epoch seconds of its last poll, updated in place. owner: when given,
    only watches with that owner (or no owner) are polled. transient(e): True for an error to skip
    this round without a line. fails: watch id -> consecutive hard failures, updated in place; a
    watch that fails 3 times in a row is stopped with a STOPPED line.
    """
    transient = transient or _never
    fails = {} if fails is None else fails
    lines, cursors = [], []
    for wid in sorted(watches):
        w = watches[wid]
        try:
            if w.get("closed") or w.get("stopped"):
                continue
            if owner and w.get("owner") and w["owner"] != owner:
                continue
            ls, cs = _poll_one(wid, w, get_call, now, last, fails)
        except Exception as e:
            log.debug("%s failed %s", "poll_watches", type(e).__name__)
            ls, cs = _failure(wid, w, e, transient, fails)
            if isinstance(e, SignInFailed):
                last[wid] = now + SIGN_IN_RETRY_SECONDS - 60  # the 60 s poll floor makes up the rest
        lines.extend(ls)
        cursors.extend(cs)
    return lines, cursors
