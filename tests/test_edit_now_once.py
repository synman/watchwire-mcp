"""A watch is easier than a loop: change it in place, see what it sees now, end it after one wake, no id to invent."""

import asyncio
import re
import threading

import pytest

import sdk_names
from watchwire_mcp import mcpcall, poller, reading, server, watch
from watchwire_mcp.adapters import azure, jira, mcp as mcp_source, process, smoke_pack
from watchwire_mcp.store import Store

OWNER, OTHER = "a@node-b", "b@node-a"
T0 = 1_000_000


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "w.db"))


@pytest.fixture(autouse=True)
def fresh_readings():
    reading._HELD.clear()
    mcp_source._STATE.clear()
    yield
    reading._HELD.clear()
    mcp_source._STATE.clear()


def tool(store, name):
    fn = server.build_server(store)._tool_manager.get_tool(name).fn
    return getattr(fn, "__wrapped__", fn)


def rounds(store, monkeypatch, *snaps, source=jira):
    """A poller whose source gives these snapshots in turn, one a round, and the wakes it sends."""
    left, sent, now = list(snaps), [], [T0]
    monkeypatch.setattr(source, "snapshot", lambda call, target: left.pop(0))
    made = poller.Poller(store, lambda owner, body: sent.append(body) or True, clock=lambda: now[0],
                         call_for=lambda adapter: None)

    def step():
        before = len(sent)
        made.step()
        now[0] += 400
        return sent[before:]
    return step


def issue(status, closed=False):
    return {"key": "X-1", "updated": "1", "status": status, "assignee": None, "comments": {}, "closed": closed}


# watch_edit

def test_an_edit_keeps_the_place_and_the_next_wake_shows_it(store, monkeypatch):
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0, instructions="old words")
    step = rounds(store, monkeypatch, issue("Open"), issue("Done"))
    assert step() == []
    held = store.get("w1")["cursor"]
    edited = tool(store, "watch_edit")("w1", OWNER, instructions="new words", confirmed=True)["edited"]
    assert edited["instructions"] == "new words" and "cursor" not in edited
    assert store.get("w1")["cursor"] == held
    body, = step()
    assert "| new words" in body and "old words" not in body and "NEW w1 src=jira" in body


def test_an_edit_previews_and_changes_nothing(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0, instructions="old")
    before = store.get("w1")
    preview = tool(store, "watch_edit")("w1", OWNER, instructions="new", once=True)
    assert preview["confirmation_required"] is True
    assert preview["target"]["before"] == {"instructions": "old", "once": False}
    assert preview["target"]["after"] == {"instructions": "new", "once": True}
    assert store.get("w1") == before
    with pytest.raises(KeyError):
        store.edit("w1", OTHER, {"once": True})
    assert store.get("w1") == before


def test_an_edit_touches_only_what_is_given(store, monkeypatch):
    monkeypatch.setattr(server.time, "time", lambda: T0)
    store.add("w1", "jira", {"key": "X-1"}, OWNER, days=1, now=T0, instructions="keep")
    edit = tool(store, "watch_edit")
    assert edit("w1", OWNER, days=3, confirmed=True)["edited"]["expires"] == T0 + 3 * 86400
    assert store.get("w1")["instructions"] == "keep"
    assert edit("w1", OWNER, days=0, confirmed=True)["edited"]["expires"] is None
    assert edit("w1", OWNER, instructions="", confirmed=True)["edited"]["instructions"] is None
    assert edit("w1", OWNER, once=True, confirmed=True)["edited"]["once"] is True
    assert edit("w1", OWNER, once=False, confirmed=True)["edited"]["once"] is False


@pytest.mark.parametrize("change, text", [
    ({}, "nothing to change"),
    ({"instructions": "  "}, "must not be empty"),
    ({"days": -1}, "days must be a positive number"),
    ({"days": float("nan")}, "days must be a positive number"),
    ({"days": True}, "days must be a positive number"),
])
def test_a_bad_edit_is_refused(store, change, text):
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0)
    with pytest.raises(ValueError, match=text):
        tool(store, "watch_edit")("w1", OWNER, confirmed=True, **change)


def test_only_a_live_watch_of_its_owner_is_edited(store):
    edit = tool(store, "watch_edit")
    with pytest.raises(ValueError, match="no such watch: w1"):
        edit("w1", OWNER, once=True)
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0)
    with pytest.raises(ValueError, match="owner does not match"):
        edit("w1", OTHER, once=True, confirmed=True)
    store.apply_cursor("w1", {"closed": True})
    with pytest.raises(ValueError, match="this watch has ended"):
        edit("w1", OWNER, once=True, confirmed=True)
    store.add("w2", "jira", {"key": "X-1"}, OWNER, now=T0)
    store.apply_cursor("w2", {"stopped": "429"})
    with pytest.raises(ValueError, match="this watch has ended"):
        edit("w2", OWNER, once=True, confirmed=True)


@pytest.mark.parametrize("end", [{"closed": True}, {"stopped": "429"}])
def test_a_watch_that_ends_during_the_edit_is_not_changed(store, end):
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0)
    store.apply_cursor("w1", end)
    with pytest.raises(KeyError):
        store.edit("w1", OWNER, {"once": True})
    with pytest.raises(KeyError):
        store.edit("w1", OTHER, {"once": True})
    with pytest.raises(ValueError):
        store.edit("w1", OWNER, {"cursor": "x"})


def test_a_timer_edit_keeps_its_schedule_and_its_end(store, monkeypatch):
    monkeypatch.setattr(server.time, "time", lambda: T0)
    tool(store, "watch_add")("timer", {"every": "2d"}, OWNER, "t1", confirmed=True)
    edit, held = tool(store, "watch_edit"), store.get("t1")["cursor"]
    assert edit("t1", OWNER, instructions="next step", days=9, confirmed=True)["edited"]["timer"]["next_at"] == T0 + 2 * 86400
    assert store.get("t1")["cursor"] == held
    for change, text in (({"days": 0}, "a timer always ends"), ({"days": 1}, "end before its next tick"),
                         ({"once": True}, "takes no once")):
        with pytest.raises(ValueError, match=text):
            edit("t1", OWNER, confirmed=True, **change)


# once

def test_a_once_watch_says_so_and_ends_with_its_first_wake(store, monkeypatch):
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0, once=True)
    step = rounds(store, monkeypatch, issue("Open"), issue("Done"), issue("Open"))
    assert step() == [] and store.get("w1")["closed"] is False
    body, = step()
    assert "NEW w1 src=jira" in body and "CLOSED w1 src=jira :: ended after its first wake, as asked" in body
    assert store.get("w1")["closed"] is True and store.get("w1")["cursor"]["status"] == "Done"
    assert [e["kind"] for e in store.events("w1")["events"]] == ["NEW", "CLOSED"]
    assert step() == []


def test_a_once_watch_whose_wake_is_not_delivered_stays(store, monkeypatch):
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0, once=True)
    snaps, ok, now = [issue("Open"), issue("Done"), issue("Done")], [False], [T0]
    monkeypatch.setattr(jira, "snapshot", lambda call, target: snaps.pop(0))
    made = poller.Poller(store, lambda owner, body: ok[0], clock=lambda: now[0], call_for=lambda adapter: None)
    for _ in range(2):
        made.step()
        now[0] += 400
    assert store.get("w1")["closed"] is False
    ok[0] = True
    assert made.step() == [OWNER] and store.get("w1")["closed"] is True


def test_a_record_that_ends_gives_one_closed_line(store, monkeypatch):
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0, once=True)
    step = rounds(store, monkeypatch, issue("Open"), issue("Done", closed=True))
    step()
    body, = step()
    assert body.count("CLOSED w1") == 1


def node(stale=False, down=()):
    return {"ref": "node-a", "limit": 300, "stale": stale, "down": list(down), "up": [], "closed": False,
            "kinds": {"job": "process"}}


def test_a_broken_reading_does_not_end_a_once_watch(store, monkeypatch):
    target = {"node": "node-a", "checks": [{"name": "job", "kind": "process", "match": "x"}]}
    store.add("p1", "process", target, OWNER, now=T0, once=True)
    step = rounds(store, monkeypatch, node(), node(stale=True), node(), node(down=["job"]), source=process)
    step()
    assert "report stale" in step()[0] and store.get("p1")["closed"] is False
    assert "reporting again" in step()[0] and store.get("p1")["closed"] is False
    assert "Process job down" in step()[0] and store.get("p1")["closed"] is True


def pack(status, *failing):
    return {"ref": "p", "status": status, "failed": len(failing), "total": 3, "failing": list(failing), "closed": False}


@pytest.mark.parametrize("before,after", [((), ("https://example.com/a",)), (("https://example.com/a",), ())])
def test_a_once_smoke_pack_watch_ends_when_the_pack_breaks_or_heals(store, monkeypatch, before, after):
    names = {True: "failed", False: "passed"}
    store.add("s1", "smoke_pack", {"pack": "p"}, OWNER, now=T0, once=True)
    step = rounds(store, monkeypatch, pack(names[bool(before)], *before), pack(names[bool(after)], *after),
                  source=smoke_pack)
    step()
    body, = step()
    assert "%s → %s" % (names[bool(before)], names[bool(after)]) in body and "CLOSED s1" in body
    assert store.get("s1")["closed"] is True


def test_a_check_that_cannot_be_read_does_not_end_a_once_watch(store, monkeypatch):
    store.add("p1", "process", {"node": "node-a", "checks": []}, OWNER, now=T0, once=True)
    step = rounds(store, monkeypatch, node(), dict(node(down=["job"]), unread=["job"]), node(down=["job"]),
                  source=process)
    assert step() == []
    body, = step()
    assert "Check job could not be read on node-a" in body and "Process job down" not in body
    assert store.get("p1")["closed"] is False
    body, = step()
    assert "Process job down on node-a" in body and "CLOSED p1" in body


def test_a_tool_that_breaks_and_reads_again_does_not_end_a_once_watch(store, monkeypatch):
    def seen(holds, failing=False):
        return {"ref": "metrics-mcp/get_count", "pred": "above 5", "closed": False, "failing": failing,
                "error": "no route" if failing else None, "ready": True, "holds": holds, "digest": "d", "value": "1"}
    store.add("m1", "mcp", call_target(), OWNER, now=T0, once=True)
    step = rounds(store, monkeypatch, seen(False), seen(False, failing=True), seen(False), seen(True), source=mcp_source)
    step()
    assert "failing: no route" in step()[0] and store.get("m1")["closed"] is False
    assert "reading again" in step()[0] and store.get("m1")["closed"] is False
    assert step() and store.get("m1")["closed"] is True


def test_a_once_chat_ends_and_leaves_the_other_watch(store):
    store.add("c1", "chat", {"id": "x"}, OWNER, now=T0, once=True)
    store.add("c2", "chat", {"id": "x"}, OWNER, now=T0)
    now, post = [T0], {"id": str((T0 + 5) * 1000), "text": "hello there", "sender": "Sam", "type": "text"}

    class Client:
        def call(self, name, args):
            return {"messages": [post]}
    made = poller.Poller(store, lambda owner, body: True, clock=lambda: now[0], chat_client=Client)
    made.step()
    now[0] += 90
    assert made.step() == [OWNER]
    assert store.get("c1")["closed"] is True and store.get("c2")["closed"] is False


def test_a_timer_takes_no_once(store):
    with pytest.raises(ValueError, match="takes no once"):
        tool(store, "watch_add")("timer", {"every": "1h"}, OWNER, "t1", once=True, confirmed=True)


# watch_add without an id

def test_an_id_is_made_when_none_is_given(store):
    add = tool(store, "watch_add")
    preview = add("jira", {"key": "X-1"}, OWNER, once=True)["target"]
    assert preview["watch_id"] is None and preview["once"] is True
    made = [add("jira", {"key": "X-1"}, OWNER, once=True, confirmed=True)["added"] for _ in range(2)]
    assert all(re.fullmatch(r"jira-[0-9a-f]{8}", w["id"]) and w["once"] for w in made)
    assert made[0]["id"] != made[1]["id"]
    assert {w["id"] for w in store.list(OWNER)} == {w["id"] for w in made}


def test_a_bad_number_of_days_is_refused_in_the_preview(store):
    with pytest.raises(ValueError, match="days must be a positive number"):
        tool(store, "watch_add")("jira", {"key": "X-1"}, OWNER, days=-1)


def test_the_way_to_choose_comes_first(store):
    found = tool(store, "watch_sources")()
    assert next(iter(found)) == "how_to_choose" and len(found["how_to_choose"]) == 6
    assert any("timer watch, never a session loop" in line for line in found["how_to_choose"])


# watch_now and the reading in watch_add

@pytest.mark.real_reading
def test_now_reads_the_source_and_moves_nothing(store, monkeypatch):
    store.add("w1", "jira", {"key": "X-1"}, OWNER, now=T0)
    reads = []
    monkeypatch.setattr(jira, "snapshot", lambda call, target: reads.append(1) or issue("Open"))
    before, now = store.get("w1"), tool(store, "watch_now")
    first = now("w1")
    assert first["active"] is True and '"status": "Open"' in first["now"]["value"]
    assert now("w1") == first and len(reads) == 1
    assert store.get("w1") == before
    with pytest.raises(ValueError, match="no such watch"):
        now("nope")


@pytest.mark.real_reading
def test_add_shows_the_reading_in_both_answers(store, monkeypatch):
    monkeypatch.setattr(jira, "snapshot", lambda call, target: issue("Open", closed=True))
    add = tool(store, "watch_add")
    for confirmed in (False, True):
        now = add("jira", {"key": "X-1"}, OWNER, confirmed=confirmed)["now"]
        assert '"status": "Open"' in now["value"] and "closed already" in now["notes"][0]


@pytest.mark.real_reading
def test_a_source_that_fails_says_so_and_the_watch_is_still_added(store, monkeypatch):
    def broken(call, target):
        raise RuntimeError("no route " + "Ab1" * 16)
    monkeypatch.setattr(jira, "snapshot", broken)
    answer = tool(store, "watch_add")("jira", {"key": "X-1"}, OWNER, "w1", confirmed=True)
    assert answer["now"]["error"].startswith("RuntimeError: no route [masked")
    assert store.get("w1")["closed"] is False


def test_an_answer_is_reused_for_a_minute_then_read_again(monkeypatch):
    clock, reads = [T0], []
    monkeypatch.setattr(jira, "snapshot", lambda call, target: reads.append(1) or issue("Open"))
    look = REAL_LOOK
    for at, total in ((T0, 1), (T0 + 59, 1), (T0 + 60, 2)):
        clock[0] = at
        look("jira", {"key": "X-1"}, clock=lambda: clock[0])
        assert len(reads) == total
    look("jira", {"key": "X-2"}, clock=lambda: clock[0])
    assert len(reads) == 3


REAL_LOOK = reading.look


def test_a_slow_source_answers_pending_then_the_value(monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(jira, "snapshot", lambda call, target: gate.wait(10) and issue("Open"))
    found = REAL_LOOK("jira", {"key": "X-1"}, clock=lambda: T0, wait=0.05)
    assert "watch_now" in found["pending"] and found["read_at"] == T0
    gate.set()
    assert "Open" in REAL_LOOK("jira", {"key": "X-1"}, clock=lambda: T0 + 5)["value"]


def test_a_long_value_is_cut(monkeypatch):
    monkeypatch.setattr(jira, "snapshot", lambda call, target: dict(issue("a b " * 1000)))
    value = REAL_LOOK("jira", {"key": "X-1"})["value"]
    assert len(value) < reading.VALUE_CHARS + 60 and "more characters]" in value


def call_target(**more):
    return {"server": "metrics-mcp", "tool": "get_count", "predicate": {"kind": "above", "value": 5}, **more}


def answering(value):
    def call(name, args):
        if name == "tools/list":
            return [{"name": "get_count", "annotations": {"readOnlyHint": True}}]
        if isinstance(value, Exception):
            raise value
        return value
    return call


def test_a_tool_reading_waits_for_its_run_and_says_when_it_is_true_already(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_SERVERS", "metrics-mcp")
    monkeypatch.setattr(mcp_source, "default_call", answering(9))
    found = REAL_LOOK("mcp", call_target())
    assert '"value": "9"' in found["value"] and "true already" in found["notes"][0]
    monkeypatch.setattr(mcp_source, "default_call", answering(1))
    assert REAL_LOOK("mcp", call_target(arguments={"a": 1}))["notes"] == []


AZURE_TARGET = {"check": "count", "az": [["group", "list"]], "predicate": {"kind": "above", "value": 5}}


@pytest.mark.parametrize("source,name,target", [(mcp_source, "mcp", call_target()), (azure, "azure", AZURE_TARGET)])
def test_a_kept_answer_carries_the_time_of_its_own_run(monkeypatch, source, name, target):
    """The value can be a whole interval old. read_at is the time it was read, not the time you looked."""
    monkeypatch.setenv("WATCHWIRE_MCP_SERVERS", "metrics-mcp")
    monkeypatch.setattr(source, "_STATE", {})
    clock, reply = [T0], [answering(9)]
    monkeypatch.setattr(source, "default_call", lambda *args: reply[0](*args))
    monkeypatch.setattr(source.time, "time", lambda: clock[0])

    def look(later, due=False):
        clock[0] += later
        reading._HELD.clear()
        if due:
            source._STATE[source._key(target)]["checked"] -= source.interval_of(target)
        found = REAL_LOOK(name, target, clock=lambda: clock[0])
        assert '"value": "9"' in found["value"]
        return found["read_at"]
    assert look(0) == T0
    assert look(500) == T0
    assert look(500, due=True) == T0 + 1000
    reply[0] = answering(RuntimeError("no route"))
    assert look(500, due=True) == T0 + 1000


def test_a_tool_reading_that_fails_gives_the_reason(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_SERVERS", "metrics-mcp")
    monkeypatch.setattr(mcp_source, "default_call", answering(RuntimeError("not today")))
    assert REAL_LOOK("mcp", call_target())["error"] == "not today"


def test_a_rate_limit_seen_by_a_reading_still_stops_the_watch(store, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_SERVERS", "metrics-mcp")
    monkeypatch.setattr(mcp_source, "default_call", answering(mcp_source.Throttled("status 429 from metrics-mcp")))
    assert "429" in REAL_LOOK("mcp", call_target())["error"]
    store.add("m1", "mcp", call_target(), OWNER, now=T0)
    sent = []
    poller.Poller(store, lambda owner, body: sent.append(body) or True, clock=lambda: T0).step()
    assert "STOPPED m1" in sent[0] and store.get("m1")["stopped"] == "429"


def test_a_chat_reading_shows_what_would_have_woken_the_owner(monkeypatch):
    asked = []

    class Client:
        def call(self, name, args):
            asked.append(args)
            return {"messages": [{"id": str(T0 * 1000 - n), "text": text, "sender": "Sam", "type": "text"}
                                 for n, text in ((5, "please review"), (9, "[helper-bot] done"))]}
    monkeypatch.setattr(mcpcall, "client_for", lambda mount: Client())
    found = REAL_LOOK("chat", {"id": "x"}, clock=lambda: T0)
    assert "please review" in found["value"] and "helper-bot" not in found["value"]
    assert found["notes"] == ["1 messages of the last 24 hours would have woken you"]
    assert asked[0]["sinceEpochMs"] == (T0 - 86400) * 1000 + 1


def test_a_timer_shows_its_schedule(store):
    tool(store, "watch_add")("timer", {"every": "1h"}, OWNER, "t1", confirmed=True)
    assert tool(store, "watch_now")("t1")["now"]["value"]["next_at"] == store.get("t1")["cursor"]["next"]


def test_a_tool_that_may_wait_runs_off_the_event_loop(store, monkeypatch):
    seen = []
    monkeypatch.setattr(reading, "look", lambda source, target: seen.append(threading.current_thread()) or {})
    manager = server.build_server(store)._tool_manager
    asyncio.run(sdk_names.call_tool(manager, "watch_add", {"source": "jira", "target": {"key": "X-1"}, "owner": OWNER}))
    assert seen[0] is not threading.main_thread()
