"""Timer watch source: wake the owner after a delay, at a clock time, or again and again.

Pure functions only. A timer reads nothing, so it has no snapshot and no diff. Its cursor is its schedule:
the poller asks due(), sends line(), then saves fired(); watch_tick saves answered().
"""

import logging
import re
from datetime import datetime, timezone

log = logging.getLogger(__name__)

SOURCE = "timer"
MOUNT = None
MIN_POLL = 15
MIN_SECONDS = 60
MAX_SECONDS = 366 * 86400
DEFAULT_DAYS = 30        # how long a repeating timer runs, and how long a one-shot waits for an absent owner
MAX_HELD = 3             # due times passed over for an unanswered wake before the timer speaks again
MAX_RESET_BY = 10
MAX_REASON = 200
LATE_SECONDS = 120       # a wake this late says so, and counts as late for the shortest repeat
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
DURATION = re.compile(r"([1-9][0-9]{0,8})([smhd])")


def seconds(text, name):
    """A duration such as 90s, 45m, 4h or 1d as whole seconds, never under a minute. Raises ValueError."""
    match = DURATION.fullmatch(text) if isinstance(text, str) else None
    if not match:
        raise ValueError("timer %s must be a whole number and a unit, such as 90s, 45m, 4h or 1d" % name)
    value = int(match.group(1)) * UNITS[match.group(2)]
    if value > MAX_SECONDS:
        raise ValueError("timer %s must be at most 366 days" % name)
    return max(value, MIN_SECONDS)


def rounded(text, name):
    """The note for a duration that seconds() raised to a minute, or None."""
    match = DURATION.fullmatch(text)
    raised = match and int(match.group(1)) * UNITS[match.group(2)] < MIN_SECONDS
    return "%s %s is under a minute, so it became 60s" % (name, text) if raised else None


def check_floor(text, name, floor):
    """Raise ValueError when a repeat comes sooner than floor, the shortest this service allows, if it sets one."""
    if floor is not None and seconds(text, name) < seconds(floor, "floor"):
        raise ValueError("timer %s %s is under %s, the shortest repeat this service allows (WATCHWIRE_TIMER_FLOOR). "
                         "To be woken sooner, watch the thing you wait for: it wakes you when it changes"
                         % (name, text, floor))


def _clock_time(text):
    try:
        when = datetime.fromisoformat(re.sub(r"[zZ]$", "+00:00", text))
    except (TypeError, ValueError) as exc:
        log.debug("%s skipped %s", "_clock_time", type(exc).__name__)
        when = None
    if when is None or when.tzinfo is None:
        raise ValueError("timer at must be a date and time with its offset, such as 2026-01-31T09:00-05:00")
    return int(when.timestamp())


def _stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _span(count):
    for unit in ("d", "h", "m"):
        if count >= UNITS[unit] and count % UNITS[unit] == 0:
            return "%d%s" % (count // UNITS[unit], unit)
    return "%ds" % count if count < 60 else "%dm" % (count // 60)


def _step(target):
    """Seconds a push from another watch adds: the repeat interval, else the one-shot delay."""
    if target.get("every") is not None:
        return seconds(target.get("every"), "every")
    return seconds(target.get("after"), "after")


def check_target(target, now, floor=None):
    """Raise ValueError unless target is a timer this module can run from now on, no more often than floor."""
    every, after, at = target.get("every"), target.get("after"), target.get("at")
    if every is None and after is None and at is None:
        raise ValueError("timer needs every (repeat), after (one delay) or at (a clock time)")
    if after is not None and at is not None:
        raise ValueError("timer takes after or at, not both")
    if every is not None:
        seconds(every, "every")
        check_floor(every, "every", floor)
    if after is not None:
        seconds(after, "after")
    if at is not None:
        when = _clock_time(at)
        if when <= now:
            raise ValueError("timer at is in the past: %s" % _stamp(when))
        if when > now + MAX_SECONDS:
            raise ValueError("timer at must be at most 366 days away")
    held = target.get("hold_unanswered")
    if held is not None and not isinstance(held, bool):
        raise ValueError("timer hold_unanswered must be true or false")
    if held and every is None:
        raise ValueError("timer hold_unanswered needs every")
    names = target.get("reset_by")
    if names is not None:
        if (not isinstance(names, list) or not 1 <= len(names) <= MAX_RESET_BY
                or not all(isinstance(name, str) and name for name in names)):
            raise ValueError("timer reset_by must be a list of 1 to %d watch ids" % MAX_RESET_BY)
        if every is None and after is None:
            raise ValueError("timer reset_by needs every or after, the time an event adds")


def notes(target):
    """What check_target changed about the owner's request, in words."""
    found = [rounded(target.get(name), name) for name in ("every", "after") if target.get(name) is not None]
    return [note for note in found if note]


def start(target, now):
    """The schedule of a new timer."""
    if target.get("at") is not None:
        first = _clock_time(target.get("at"))
    elif target.get("after") is not None:
        first = now + seconds(target.get("after"), "after")
    else:
        first = now + seconds(target.get("every"), "every")
    return {"next": first, "ticks": 0, "waiting": False, "held": 0, "quiet": False, "quiet_run": 0,
            "reason": None}


def default_expiry(target, state, now):
    """When a timer added without days ends."""
    first = now if target.get("every") is not None else state["next"]
    return first + DEFAULT_DAYS * 86400


def raised(target, state, floor):
    """The (target, state) of a stored repeating timer brought up to floor, or None when it needs no change. The
    next tick moves by what the repeat gained, but a first tick the owner set with after or at stays."""
    every = target.get("every")
    if floor is None or every is None:
        return None
    gained = seconds(floor, "floor") - seconds(every, "every")
    if gained <= 0:
        return None
    after = dict(state, raised_from=state.get("raised_from") or every)
    if state["ticks"] or (target.get("after") is None and target.get("at") is None):
        after["next"] = state["next"] + gained
    return dict(target, every=floor), after


def _advance(target, due, now, floor=None):
    """The first repeat after now on the rhythm that due sits on, and how many repeats went by unsent. floor is
    given when a wake goes out now: after a late one the next would come too soon, so it moves one repeat on."""
    every = seconds(target.get("every"), "every")
    steps = max(0, now - due) // every + 1
    following = due + steps * every
    if floor is not None and now - due >= LATE_SECONDS and following < now + seconds(floor, "floor"):
        following += every
    return following, steps - 1


def passes_over(target, state):
    """True when this due time is held because the last wake was not answered yet."""
    return bool(target.get("hold_unanswered") and state["waiting"] and state["held"] < MAX_HELD)


def passed_over(target, state, now):
    following, missed = _advance(target, state["next"], now)
    return dict(state, next=following, held=min(MAX_HELD, state["held"] + 1 + missed))


def line(target, state, now, floor=None):
    """The text of a wake: which tick it is, what was missed, and when the next one is."""
    parts = ["Timer tick %d" % (state["ticks"] + 1)]
    late = now - state["next"]
    if late >= LATE_SECONDS:
        parts.append("%s late, your session or the service was away" % _span(late // 60 * 60))
    if target.get("every") is not None:
        following, missed = _advance(target, state["next"], now, floor)
        if missed:
            parts.append("%d missed and folded into this one" % missed)
        if state["held"]:
            parts.append("%d held, the last wake was never answered" % state["held"])
        if state["quiet"] and state["quiet_run"]:
            parts.append("%d quiet in a row" % state["quiet_run"])
        parts.append("next at %s" % _stamp(following))
    else:
        parts.append("last one, this timer is done")
    if state["reason"]:
        parts.append("reason given: %s" % state["reason"])
    return "; ".join(parts)


def fired(target, state, now, floor=None):
    """The schedule after a sent wake, or None when the timer is done."""
    if target.get("every") is None:
        return None
    following, _missed = _advance(target, state["next"], now, floor)
    return dict(state, next=following, ticks=state["ticks"] + 1, waiting=True, held=0, quiet=False,
                quiet_run=state["quiet_run"] if state["quiet"] else 0, reason=None)


def pushed(target, state, now):
    """The schedule after another of the owner's watches woke them: at least one full step from now."""
    return dict(state, next=max(state["next"], now + _step(target)))


def answered(state, now, next_in=None, reason=None, quiet=False):
    """The schedule after the owner answered a tick with watch_tick. Raises ValueError."""
    if reason is not None:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be text")
        reason = " ".join(reason.split())
        if len(reason) > MAX_REASON:
            raise ValueError("reason must be at most %d characters" % MAX_REASON)
    run = state["quiet_run"]
    if quiet:
        run = run if state["quiet"] else run + 1
    else:
        run = 0
    after = dict(state, waiting=False, held=0, quiet=bool(quiet), quiet_run=run)
    if reason is not None:
        after["reason"] = reason
    if next_in is not None:
        after["next"] = now + seconds(next_in, "next_in")
    return after


def public(state):
    """The schedule as watch_list shows it. raised_from is there only for a timer raised() changed."""
    shown = {"next_at": state["next"], "ticks": state["ticks"], "quiet_run": state["quiet_run"],
             "waiting_for_answer": state["waiting"], "held": state["held"], "reason": state["reason"]}
    if state.get("raised_from"):
        shown["raised_from"] = state["raised_from"]
    return shown
