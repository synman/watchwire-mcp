"""WATCHWIRE_TIMER_FLOOR: the shortest repeat a timer may have on this service."""

import logging
import os
import subprocess

import pytest

from test_adapter_timer import OWNER, T0, Loop, add, clock, fn, loop, store, tick  # noqa: F401  (fixtures)
from test_server import TOKEN, run_main_refused
from watchwire_mcp import config, poller, server
from watchwire_mcp.adapters import timer

HOUR = 3600
FLOOR = 4 * HOUR


@pytest.fixture
def floor(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_TIMER_FLOOR", "4h")


def ticks(sent):
    return [line for body in sent for line in body.splitlines() if "src=timer ::" in line]


def test_no_floor_leaves_a_timer_a_minute(store, clock, monkeypatch):  # noqa: F811
    monkeypatch.delenv("WATCHWIRE_TIMER_FLOOR", raising=False)
    assert config.timer_floor() is None
    assert add(store, {"every": "1m"})["timer"]["first_at"] == T0 + 60
    assert tick(store, next_in="1m")["timer"]["next_at"] == T0 + 60


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_floor_is_no_floor(monkeypatch, value):
    monkeypatch.setenv("WATCHWIRE_TIMER_FLOOR", value)
    assert config.timer_floor() is None


@pytest.mark.parametrize("value", ["4", "h", "4 h", "0h", "-4h", "4.5h", "367d", "4h30m"])
def test_a_floor_that_is_no_length_is_refused_and_not_echoed(monkeypatch, value):
    monkeypatch.setenv("WATCHWIRE_TIMER_FLOOR", value)
    with pytest.raises(ValueError, match="WATCHWIRE_TIMER_FLOOR must be a whole number and a unit") as info:
        config.timer_floor()
    assert "'" + value not in str(info.value) and str(info.value) == config._TIMER_FLOOR_REFUSAL


def test_a_bad_floor_stops_the_start(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("WATCHWIRE_TIMER_FLOOR", "soon")
    assert run_main_refused(tmp_path, monkeypatch, caplog, TOKEN, "r" * 40) == [
        "timer floor invalid, refusing to start"]


def test_a_shorter_repeat_is_refused_with_a_way_on_and_nothing_is_saved(store, clock, floor):  # noqa: F811
    for every in ("1m", "30m", "239m", "14399s"):
        with pytest.raises(ValueError) as info:
            add(store, {"every": every})
        text = str(info.value)
        assert text.startswith("timer every %s is under 4h, the shortest repeat" % every)
        assert "WATCHWIRE_TIMER_FLOOR" in text and "watch the thing you wait for" in text
    assert store.list(OWNER, "all") == []


@pytest.mark.parametrize("every", ["4h", "240m", "14400s", "5h", "1d"])
def test_a_repeat_of_the_floor_or_longer_is_taken(store, clock, floor, every):  # noqa: F811
    add(store, {"every": every})
    assert store.get("t1")["target"] == {"every": every}


def test_one_time_timers_and_a_first_tick_stay_free(store, clock, floor):  # noqa: F811
    assert add(store, {"after": "5m"}, "one")["timer"]["first_at"] == T0 + 300
    assert add(store, {"at": "1970-01-12T14:00:00Z"}, "clock")["timer"]["first_at"] == T0 + 800
    assert add(store, {"after": "5m", "every": "4h"}, "both")["timer"]["first_at"] == T0 + 300
    assert tick(store, "one", next_in="10m")["timer"]["next_at"] == T0 + 600


@pytest.mark.parametrize("confirmed", [False, True])
def test_a_repeating_timer_is_not_answered_with_a_shorter_step(store, clock, floor, confirmed):  # noqa: F811
    add(store, {"every": "6h"})
    before = store.get("t1")["cursor"]
    with pytest.raises(ValueError, match="timer next_in 239m is under 4h, the shortest repeat"):
        tick(store, confirmed=confirmed, next_in="239m")
    assert store.get("t1")["cursor"] == before
    clock.now = T0 + 100
    assert tick(store, next_in="4h")["timer"]["next_at"] == T0 + 100 + FLOOR
    assert tick(store, quiet=True)["timer"]["quiet_run"] == 1


def stored(store, target, wid="t1", **cursor):  # noqa: F811
    """A timer as it was saved before the floor was set."""
    store.add(wid, "timer", target, OWNER, now=T0, cursor=dict(timer.start(target, T0), **cursor))
    return store.get(wid)


def test_a_stored_timer_is_raised_at_start_and_says_so(store, clock, floor, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="watchwire_mcp")
    stored(store, {"every": "30m", "hold_unanswered": True}, ticks=3, next=T0 + 1800, reason="why", quiet_run=2)
    poller.raise_timers(store, "4h")
    held = store.get("t1")
    assert held["target"] == {"every": "4h", "hold_unanswered": True}
    assert held["cursor"]["next"] == T0 + 1800 + (FLOOR - 1800)
    assert (held["cursor"]["ticks"], held["cursor"]["reason"], held["cursor"]["quiet_run"]) == (3, "why", 2)
    assert "timer raised to the shortest repeat: wid=t1 every=4h" in caplog.text
    shown = fn(store, "watch_list")(OWNER)["watches"][0]
    assert shown["timer"]["raised_from"] == "30m" and shown["target"]["every"] == "4h"


def test_a_second_start_changes_nothing_and_a_higher_floor_keeps_the_first_repeat(store, clock, floor, caplog):  # noqa: F811
    stored(store, {"every": "30m"}, ticks=1)
    poller.raise_timers(store, "4h")
    once = store.get("t1")
    caplog.clear()
    caplog.set_level(logging.INFO, logger="watchwire_mcp")
    poller.raise_timers(store, "4h")
    assert store.get("t1") == once and "raised" not in caplog.text
    poller.raise_timers(store, "6h")
    after = store.get("t1")
    assert after["target"]["every"] == "6h" and after["cursor"]["raised_from"] == "30m"
    assert after["cursor"]["next"] == once["cursor"]["next"] + 2 * HOUR


@pytest.mark.parametrize("target, ticks_so_far, moved", [
    ({"every": "30m"}, 0, FLOOR - 1800),                                   # its first tick is one repeat away
    ({"every": "30m", "after": "5m"}, 0, 0),                               # the owner set this first tick
    ({"every": "30m", "at": "1970-01-12T14:00:00Z"}, 0, 0),
    ({"every": "30m", "after": "5m"}, 1, FLOOR - 1800),
    ({"every": "30m", "at": "1970-01-12T14:00:00Z"}, 1, FLOOR - 1800),
])
def test_a_raise_moves_the_next_tick_but_not_a_first_one_the_owner_set(store, clock, floor, target, ticks_so_far, moved):  # noqa: F811
    before = stored(store, target, ticks=ticks_so_far)["cursor"]["next"]
    poller.raise_timers(store, "4h")
    assert store.get("t1")["target"]["every"] == "4h"
    assert store.get("t1")["cursor"]["next"] == before + moved


def test_a_raise_leaves_every_other_watch_alone(store, clock, floor):  # noqa: F811
    stored(store, {"every": "4h"}, "same")
    stored(store, {"after": "5m"}, "once")
    stored(store, {"every": "30m"}, "over")
    store.remove("over", OWNER)
    store.add("kb", "kb", {"topic": "a"}, OWNER, now=T0, cursor={"seen": 1})
    before = [store.get(wid) for wid in ("same", "once", "kb")]
    poller.raise_timers(store, "4h")
    assert [store.get(wid) for wid in ("same", "once", "kb")] == before
    assert "raised_from" not in timer.public(store.get("same")["cursor"])


def test_a_raise_never_reads_a_watch_of_another_source(store, clock, floor, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="watchwire_mcp")
    store.add("kb", "kb", {"topic": "a", "every": "30m"}, OWNER, now=T0, cursor={"seen": 1})
    poller.raise_timers(store, "4h")
    assert store.get("kb")["target"] == {"topic": "a", "every": "30m"} and not caplog.records


def test_with_no_floor_nothing_is_raised(store, clock):  # noqa: F811
    before = stored(store, {"every": "1m"}, ticks=1)
    poller.raise_timers(store, None)
    assert store.get("t1") == before


def test_a_timer_that_cannot_be_read_does_not_stop_the_start(store, clock, floor, caplog):  # noqa: F811
    store.add("bad", "timer", {"every": 7}, OWNER, now=T0, cursor={"next": T0})
    stored(store, {"every": "30m"}, "good")
    poller.raise_timers(store, "4h")
    assert store.get("good")["target"]["every"] == "4h"
    assert store.get("bad")["target"] == {"every": 7}
    assert "timer not raised: wid=bad error=ValueError" in caplog.text


def test_the_service_raises_stored_timers_before_it_polls(tmp_path, monkeypatch):
    import uvicorn

    from watchwire_mcp.store import Store
    path = str(tmp_path / "m.db")
    held = Store(path)
    held.add("t1", "timer", {"every": "30m"}, OWNER, now=T0, cursor=timer.start({"every": "30m"}, T0))
    seen = []

    class Quiet:
        def __init__(self, store, send, beat):
            seen.append(store.get("t1")["target"]["every"])

        def run(self, stop):
            pass

    monkeypatch.setenv("WATCHWIRE_DB", path)
    monkeypatch.setenv("WATCHWIRE_TIMER_FLOOR", "4h")
    monkeypatch.delenv("WATCHWIRE_AGENT_URL", raising=False)
    monkeypatch.setattr(config, "setup_logging", lambda: None)
    monkeypatch.setattr(server, "admin_token", lambda get_secret=None: TOKEN)
    monkeypatch.setattr(poller, "start_runtime", lambda token: None)
    monkeypatch.setattr(poller, "patch_github", lambda: None)
    monkeypatch.setattr(poller, "Poller", Quiet)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    server.main()
    assert seen == ["4h"]


def test_two_wakes_of_one_timer_are_never_closer_than_the_floor(store, clock, floor):  # noqa: F811
    """The owner is away for a while each time. Late wakes must not be followed by an early one."""
    loop = Loop(store, clock)
    add(store, {"every": "4h"})
    woken, now = [], T0
    for away in (0, 119, 3 * HOUR, 0, FLOOR + HOUR, 0, 120, 0):
        due = store.get("t1")["cursor"]["next"]
        loop.live = False
        for now in range(due, due + away, 600):
            loop.at(now)
        loop.live = True
        now = due + away + (60 if away else 0)
        got = ticks(loop.at(now))
        assert len(got) == 1, (away, got)
        assert "next at %s" % timer._stamp(store.get("t1")["cursor"]["next"]) in got[0]
        woken.append(now)
    gaps = [b - a for a, b in zip(woken, woken[1:])]
    assert min(gaps) >= FLOOR - timer.LATE_SECONDS, gaps


@pytest.mark.parametrize("late, following, missed", [
    (0, 1, 0), (119, 1, 0), (120, 2, 0), (3 * HOUR, 2, 0), (FLOOR, 2, 1), (FLOOR + 1, 3, 1)])
def test_a_late_wake_waits_one_repeat_longer_and_counts_no_extra_miss(late, following, missed):
    target = {"every": "4h"}
    assert timer._advance(target, T0, T0 + late, "4h") == (T0 + following * FLOOR, missed)


def test_a_late_wake_keeps_its_rhythm_when_the_next_one_is_far_enough_away():
    assert timer._advance({"every": "1d"}, T0, T0 + 3 * HOUR, "4h") == (T0 + 86400, 0)
    assert timer._advance({"every": "4h"}, T0, T0 + 3 * HOUR) == (T0 + FLOOR, 0)


def test_a_tick_held_for_an_answer_moves_on_the_rhythm(store, clock, floor):  # noqa: F811
    """A held tick wakes nobody, so nothing comes too soon after it."""
    loop = Loop(store, clock)
    add(store, {"every": "4h", "hold_unanswered": True})
    assert len(ticks(loop.at(T0 + FLOOR))) == 1
    assert loop.at(T0 + 2 * FLOOR + HOUR) == []
    assert store.get("t1")["cursor"]["next"] == T0 + 3 * FLOOR


def test_the_floor_is_on_the_timers_own_line_and_only_when_set(store, monkeypatch):  # noqa: F811
    def line():
        return {s["source"]: s["use_for"] for s in fn(store, "watch_sources")()["sources"]}
    monkeypatch.delenv("WATCHWIRE_TIMER_FLOOR", raising=False)
    plain = line()
    assert plain["timer"] == server.USE_FOR["timer"]
    monkeypatch.setenv("WATCHWIRE_TIMER_FLOOR", "4h")
    told = line()
    assert told.pop("timer") == server.USE_FOR["timer"] + "; the shortest repeat here is 4h"
    plain.pop("timer")
    assert told == plain


@pytest.mark.parametrize("value, taken", [("", True), ("4h", True), ("30m", True), ("4", False), ("4h x", False),
                                          ("0h", False), ("4h|x", False), ("60s", True),
                                          ("366d", True), ("367d", False), ("999999999d", False), ("8784h", True),
                                          ("8785h", False)])
def test_the_deploy_takes_only_a_length_of_time_the_service_takes(monkeypatch, value, taken):
    """A length the service refuses would show only after the unit is installed, so the script refuses it first."""
    monkeypatch.setenv("WATCHWIRE_TIMER_FLOOR", value)
    if taken:
        config.timer_floor()
    else:
        with pytest.raises(ValueError):
            config.timer_floor()
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy", "deploy.sh")
    with open(script, encoding="utf-8") as fh:
        lines = [row for row in fh if row.startswith(("TIMER_FLOOR=", '[[ "$TIMER_FLOOR"', '[[ -z "$TIMER_FLOOR"'))]
    assert len(lines) == 3
    done = subprocess.run(["bash", "-uc", "".join(lines) + "echo taken"], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "WATCHWIRE_DEPLOY_TIMER_FLOOR": value})
    assert (done.returncode, done.stdout.strip().endswith("taken")) == ((0, True) if taken else (2, False))
