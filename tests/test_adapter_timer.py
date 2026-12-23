import asyncio

import pytest

import sdk_names
from watchwire_mcp import poller, server
from watchwire_mcp.adapters import timer
from watchwire_mcp.store import Store

OWNER = "a@node-a"
OTHER = "b@node-a"
T0 = 1_000_000


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "w.db"))


@pytest.fixture
def clock(monkeypatch):
    """One clock for the server and the poller."""
    class Clock:
        now = T0
    monkeypatch.setattr(server.time, "time", lambda: Clock.now)
    return Clock


class Loop:
    def __init__(self, store, clock):
        self.sent, self.live, self.hook, self.clock = [], True, None, clock
        self.poller = poller.Poller(store, self.send, clock=lambda: clock.now, chat_client=object)

    def send(self, owner, body):
        if self.hook:
            self.hook()
        if self.live:
            self.sent.append(body)
        return self.live

    def at(self, now):
        """The wakes of one round at now."""
        self.clock.now, before = now, len(self.sent)
        self.poller.step()
        return self.sent[before:]


@pytest.fixture
def loop(store, clock):
    return Loop(store, clock)


def fn(store, name):
    found = server.build_server(store)._tool_manager.get_tool(name).fn
    return getattr(found, "__wrapped__", found)


def add(store, target, wid="t1", owner=OWNER, **more):
    return fn(store, "watch_add")("timer", target, owner, wid, confirmed=True, **more)


def tick(store, wid="t1", owner=OWNER, confirmed=True, **more):
    return fn(store, "watch_tick")(wid, owner, confirmed=confirmed, **more)


def test_repeat_fires_on_its_rhythm_with_instructions_each_time(store, loop):
    add(store, {"every": "20m"}, instructions="Do step one.\nThen step two.")
    assert loop.at(T0 + 1199) == []
    for nth in (1, 2, 3):
        body, = loop.at(T0 + 1200 * nth + 10)
        assert "NEW t1 src=timer :: Timer tick %d; next at " % nth in body
        assert "Do step one." in body and "Then step two." in body
        assert loop.at(T0 + 1200 * nth + 25) == []
    assert store.get("t1")["cursor"]["next"] == T0 + 4800


@pytest.mark.parametrize("target, when", [
    ({"after": "2h"}, T0 + 7200), ({"at": "1970-01-12T13:46:40Z"}, T0 + 0)])
def test_one_shot_fires_once_and_closes(store, loop, clock, target, when):
    clock.now = T0 - 100
    if "after" in target:
        when -= 100
    add(store, target)
    assert loop.at(when - 1) == []
    body, = loop.at(when)
    assert "last one, this timer is done" in body
    assert store.get("t1")["closed"]
    assert loop.at(when + 9999) == []


def test_after_sets_the_first_tick_of_a_repeat(store, loop):
    add(store, {"after": "5m", "every": "1h"})
    assert len(loop.at(T0 + 300)) == 1
    assert store.get("t1")["cursor"]["next"] == T0 + 3900


def test_under_a_minute_becomes_a_minute_and_the_owner_is_told(store, clock):
    answer = add(store, {"every": "30s"})
    assert answer["timer"] == {"first_at": T0 + 60, "notes": ["every 30s is under a minute, so it became 60s"]}
    assert tick(store, next_in="5s")["notes"] == ["next_in 5s is under a minute, so it became 60s"]


@pytest.mark.parametrize("target, text", [
    ({}, "timer needs every"), ({"every": "20"}, "whole number and a unit"),
    ({"every": 20}, "whole number and a unit"), ({"every": "0m"}, "whole number and a unit"),
    ({"every": "400d"}, "at most 366 days"), ({"after": "1h", "at": "2030-01-01T00:00Z"}, "not both"),
    ({"at": "1970-01-01T00:00Z"}, "in the past"), ({"at": "2030-01-01T00:00"}, "with its offset"),
    ({"at": "2030-01-01T00:00Z"}, "at most 366 days away"), ({"at": 5}, "with its offset"),
    ({"after": "1h", "hold_unanswered": True}, "needs every"),
    ({"every": "1h", "hold_unanswered": 1}, "true or false"),
    ({"every": "1h", "reset_by": []}, "1 to 10 watch ids"),
    ({"every": "1h", "reset_by": "w1"}, "1 to 10 watch ids"),
    ({"at": "1970-01-13T00:00Z", "reset_by": ["w1"]}, "needs every or after"),
    ({"every": "1h", "reset_by": ["gone"]}, "names no such watch"),
    ({"every": "1h", "reset_by": ["theirs"]}, "another owner's watch"),
    ({"every": "1h", "reset_by": ["mine"]}, "not a timer")])
def test_bad_targets_are_refused(store, clock, target, text):
    store.add("theirs", "jira", {"key": "X-1"}, OTHER, now=T0)
    add(store, {"every": "1h"}, wid="mine")
    with pytest.raises(ValueError, match=text):
        add(store, target)


def test_end_time_defaults_to_30_days_and_days_wins(store, clock):
    add(store, {"every": "1h"})
    add(store, {"after": "2d"}, wid="t2")
    add(store, {"every": "1h"}, wid="t3", days=90)
    assert store.get("t1")["expires"] == T0 + 30 * 86400
    assert store.get("t2")["expires"] == T0 + 32 * 86400
    assert store.get("t3")["expires"] == T0 + 90 * 86400
    with pytest.raises(ValueError, match="end before its first tick"):
        add(store, {"after": "2d"}, wid="t4", days=1)


def test_expiry_sends_one_line_and_closes(store, loop):
    add(store, {"every": "1h"}, days=1)
    body, = loop.at(T0 + 86400)
    assert "EXPIRED t1 src=timer" in body and "NEW t1" not in body
    assert store.get("t1")["closed"]


def test_no_session_holds_one_wake_and_tries_each_minute(store, loop):
    add(store, {"every": "10m"})
    loop.live = False
    tries = []
    loop.hook = lambda: tries.append(loop.clock.now)
    for now in range(T0 + 600, T0 + 720, 15):
        loop.at(now)
    assert tries == [T0 + 600, T0 + 660]
    loop.live = True
    body, = loop.at(T0 + 3000)
    assert "Timer tick 1; 40m late" in body and "4 missed and folded into this one" in body
    assert loop.at(T0 + 3015) == []
    assert store.get("t1")["cursor"]["next"] == T0 + 3600


def test_schedule_survives_a_service_restart(store, loop, clock, tmp_path):
    add(store, {"every": "10m"})
    loop.at(T0 + 600)
    again = Loop(Store(str(tmp_path / "w.db")), clock)
    assert again.at(T0 + 1199) == []
    assert "Timer tick 2" in again.at(T0 + 1200)[0]


def test_owner_sets_the_pace_and_the_repeat_goes_on(store, loop):
    add(store, {"every": "20m"})
    loop.at(T0 + 1200)
    answer = tick(store, next_in="30m", reason="the run\ntakes longer")
    assert answer["timer"]["next_at"] == T0 + 3000 and not answer["timer"]["waiting_for_answer"]
    assert loop.at(T0 + 2999) == []
    assert "reason given: the run takes longer" in loop.at(T0 + 3000)[0]
    assert store.get("t1")["cursor"]["next"] == T0 + 4200
    assert "reason given" not in loop.at(T0 + 4200)[0]


def test_quiet_ticks_are_counted_until_one_is_not(store, loop):
    add(store, {"every": "10m"})
    for nth in (1, 2, 3):
        loop.at(T0 + 600 * nth)
        tick(store, quiet=True)
        assert tick(store, quiet=True)["timer"]["quiet_run"] == nth
    assert "3 quiet in a row" in loop.at(T0 + 2400)[0]
    assert tick(store)["timer"]["quiet_run"] == 0
    assert "quiet" not in loop.at(T0 + 3000)[0]


def test_an_answer_given_while_the_wake_is_sent_is_kept(store, loop):
    add(store, {"every": "20m"})
    loop.hook = lambda: tick(store, next_in="45m")
    loop.at(T0 + 1200)
    state = store.get("t1")["cursor"]
    assert state["next"] == T0 + 1200 + 2700 and state["ticks"] == 1


def test_another_watch_pushes_the_heartbeat_out(store, loop, monkeypatch):
    store.add("w1", "process", {"node": "node-a", "checks": []}, OWNER, now=T0)
    store.add("w2", "process", {"node": "node-a", "checks": []}, OWNER, now=T0)
    add(store, {"every": "10m", "reset_by": ["w1"]})
    waking = []
    monkeypatch.setattr(loop.poller, "_read_record", lambda wid, w, now: (
        ["NEW %s src=process :: down" % wid] if wid in waking else [], []))
    waking[:] = ["w1"]
    body, = loop.at(T0 + 600)
    assert "NEW w1" in body and "src=timer" not in body
    assert store.get("t1")["cursor"]["next"] == T0 + 1200
    waking[:] = ["w2"]
    body, = loop.at(T0 + 1200)
    assert "NEW w2" in body and "NEW t1 src=timer" in body


def test_hold_unanswered_holds_three_then_speaks(store, loop):
    add(store, {"every": "10m", "hold_unanswered": True})
    assert len(loop.at(T0 + 600)) == 1
    for nth in (2, 3, 4):
        assert loop.at(T0 + 600 * nth) == []
    assert "3 held, the last wake was never answered" in loop.at(T0 + 3000)[0]
    tick(store)
    assert len(loop.at(T0 + 3600)) == 1


def test_tick_previews_and_refuses(store, loop):
    add(store, {"every": "1h"}, days=1)
    before = store.get("t1")["cursor"]
    preview = tick(store, confirmed=False, next_in="2h")
    assert preview["confirmation_required"] and preview["target"]["timer"]["next_at"] == T0 + 7200
    assert store.get("t1")["cursor"] == before
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0)
    for args, text in (({"wid": "nope"}, "no such watch"), ({"owner": OTHER}, "owner does not match"),
                       ({"wid": "w1"}, "not a timer"), ({"next_in": "2d"}, "past the timer's own end"),
                       ({"reason": " "}, "reason must be text"), ({"reason": "x" * 201}, "at most 200")):
        with pytest.raises(ValueError, match=text):
            tick(store, **args)
    loop.at(T0 + 86400)
    with pytest.raises(ValueError, match="this timer has ended"):
        tick(store)


def test_list_shows_the_next_tick_and_remove_stops_it(store, loop):
    add(store, {"every": "1h"})
    tick(store, reason="slow build")
    shown, = fn(store, "watch_list")(OWNER)["watches"]
    assert shown["timer"]["next_at"] == T0 + 3600 and shown["timer"]["reason"] == "slow build"
    assert "cursor" not in shown
    fn(store, "watch_remove")("t1", OWNER, confirmed=True)
    assert loop.at(T0 + 3600) == []


def test_a_broken_schedule_stops_only_its_own_timer(store, loop):
    add(store, {"every": "1h"})
    add(store, {"every": "1h"}, wid="t2")
    store.change_cursor("t1", lambda state: {})
    body, = loop.at(T0 + 3600)
    assert "STOPPED t1 src=timer" in body and "NEW t2 src=timer" in body
    assert store.get("t1")["stopped"]


def test_the_wake_line_in_the_guide_is_the_real_one():
    state = dict(timer.start({"every": "25m"}, T0), next=1769868000, ticks=3, quiet=True, quiet_run=2,
                 reason="run takes 20m")
    line = timer.line({"every": "25m"}, state, state["next"])
    assert line == ("Timer tick 4; 2 quiet in a row; next at 2026-01-31T14:25:00Z; reason given: run takes 20m")
    with open(__file__.replace("tests/test_adapter_timer.py", "docs/operators-guide.md"), encoding="utf-8") as f:
        assert "NEW tuning-loop src=timer :: " + line in f.read()


def test_tick_is_a_write_a_client_can_see(store):
    tools = {t.name: t for t in asyncio.run(server.build_server(store).list_tools())}
    assert sdk_names.hint(tools["watch_tick"].annotations, "read_only") is False
