import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from watchwire_mcp import store as store_module
from watchwire_mcp.store import Store

OWNER = "a@node-b"


def exact(text):
    return "^" + re.escape(text) + "$"


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "w.db"))


def jira(store, wid="w1", owner=OWNER):
    return store.add(wid, "jira", {"key": "X-1"}, owner, days=7, now=1000)


def test_http_probe_is_accepted_as_a_source(store):
    store.add("h1", "http_probe", {"url": "https://probe.example.test/x"}, OWNER, now=1000)
    assert store.get("h1")["source"] == "http_probe"


def test_add_sets_expiry(store):
    w = store.add("w1", "jira", {"key": "X-1"}, OWNER, days=2, now=1000)
    assert w["expires"] == 173800
    assert w["cursor"] is None
    assert w["closed"] is False


def test_add_without_days_never_expires(store):
    w = store.add("w1", "jira", {"key": "X-1"}, OWNER, now=1000)
    assert w["expires"] is None


def test_add_duplicate_refused(store):
    jira(store)
    with pytest.raises(ValueError, match=exact("watch already exists: w1")):
        jira(store)


def test_add_unknown_source_refused(store):
    with pytest.raises(ValueError, match=exact("unknown source: nope")):
        store.add("w1", "nope", {}, OWNER)


def test_add_owner_host_refused(store):
    with pytest.raises(ValueError, match="^owner host not served: a@other. Served here: "):
        store.add("w1", "jira", {}, "a@other")


def test_add_target_must_be_object(store):
    with pytest.raises(ValueError, match=exact("target must be a JSON object")):
        store.add("w1", "jira", [], OWNER)


@pytest.mark.parametrize("days", [0, -1, True])
def test_add_days_refused(store, days):
    with pytest.raises(ValueError, match="^days must be a positive number"):
        store.add("w1", "jira", {}, OWNER, days=days)


def test_add_chat_needs_id(store):
    with pytest.raises(ValueError, match=exact("chat target needs id")):
        store.add("c1", "chat", {}, OWNER)


def test_chat_honors_days(store):
    w = store.add("c1", "chat", {"id": "19:x"}, OWNER, days=9, now=1000)
    assert w["expires"] == 1000 + 9 * 86400


def test_chat_without_days_never_expires(store):
    w = store.add("c2", "chat", {"id": "19:x"}, OWNER, now=1000)
    assert w["expires"] is None


def test_remove_owner_mismatch(store):
    jira(store)
    with pytest.raises(PermissionError, match=exact("owner does not match: w1")):
        store.remove("w1", "b@node-b")
    assert store.get("w1")["id"] == "w1"


def test_remove_unknown(store):
    with pytest.raises(KeyError):
        store.remove("nope", OWNER)


def test_remove_deletes_events(store):
    jira(store)
    store.record_events("w1", [("k", "a"), ("k", "b")], now=1000)
    store.remove("w1", OWNER)
    with pytest.raises(KeyError):
        store.get("w1")
    with pytest.raises(KeyError):
        store.events("w1")


def test_list_states_and_owner(store):
    jira(store, "w1")
    jira(store, "w2")
    store.apply_cursor("w2", {"closed": True})
    jira(store, "w3")
    store.apply_cursor("w3", {"stopped": "429"})
    jira(store, "w4", owner="b@node-b")
    assert len(store.list(OWNER, "active")) == 1
    assert len(store.list(OWNER, "closed")) == 1
    assert len(store.list(OWNER, "stopped")) == 1
    everything = store.list(OWNER, "all")
    assert len(everything) == 3
    assert "w4" not in [w["id"] for w in everything]


def test_list_bad_state(store):
    with pytest.raises(ValueError, match=exact("bad state: bogus")):
        store.list(OWNER, "bogus")


def test_apply_cursor_matches_ack(store):
    jira(store)
    store.apply_cursor("w1", {"cursor": {"a": 1}})
    store.apply_cursor("w1", {"closed": True})
    assert store.get("w1")["cursor"] == {"a": 1}
    assert store.get("w1")["closed"] is True
    store.apply_cursor("w1", {"stopped": "429"})
    assert store.get("w1")["stopped"] == "429"


def test_apply_cursor_unknown(store):
    with pytest.raises(KeyError):
        store.apply_cursor("nope", {})


def test_events_trimmed_to_200(store):
    jira(store)
    store.record_events("w1", [("k", "e%d" % i) for i in range(205)], now=1000)
    got = store.events("w1", limit=500)["events"]
    assert len(got) == 200
    assert got[0]["summary"] == "e5"
    assert got[-1]["summary"] == "e204"


def test_events_paging(store):
    jira(store)
    store.record_events("w1", [("k", "e%d" % i) for i in range(5)], now=1000)
    first = store.events("w1", since=0, limit=2)
    assert len(first["events"]) == 2
    assert first["next_seq"] == first["events"][1]["seq"]
    assert first["truncated"] is True
    second = store.events("w1", since=first["next_seq"], limit=10)
    assert [e["summary"] for e in second["events"]] == ["e2", "e3", "e4"]
    assert second["truncated"] is False


def test_poll_set_only_live(store):
    jira(store, "w1")
    store.apply_cursor("w1", {"cursor": {"a": 1}})
    jira(store, "w2")
    store.apply_cursor("w2", {"closed": True})
    jira(store, "w3")
    store.apply_cursor("w3", {"stopped": "429"})
    live = store.poll_set()
    assert list(live) == ["w1"]
    assert live["w1"]["cursor"] == {"a": 1}
    assert live["w1"]["closed"] is False
    assert live["w1"]["stopped"] is None


def test_summary_cut(store):
    jira(store)
    store.record_events("w1", [("k", "x" * 500)], now=1000)
    assert len(store.events("w1")["events"][0]["summary"]) == 300


def test_backup_keeps_newest(store, tmp_path, monkeypatch):
    jira(store)
    bk = str(tmp_path / "bk")
    paths = []
    seconds = iter(range(3))

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            # A distinct UTC second per backup stamp, with no real wait.
            return datetime(2026, 1, 1, 0, 0, next(seconds), tzinfo=tz)

    monkeypatch.setattr(store_module, "datetime", _Clock)
    for _ in range(3):
        paths.append(store.backup(bk, keep=2))
    assert sorted(os.listdir(bk)) == sorted(os.path.basename(p) for p in paths[1:])
    with closing(sqlite3.connect(paths[-1])) as copy:
        assert copy.execute("SELECT COUNT(*) FROM watches").fetchone()[0] == 1


def test_remove_clears_events_for_reuse(store):
    jira(store)
    store.record_events("w1", [("k", "a"), ("k", "b")], now=1000)
    store.remove("w1", OWNER)
    jira(store)
    assert store.events("w1")["events"] == []


def test_list_closed_and_stopped_is_stopped(store):
    jira(store)
    store.apply_cursor("w1", {"closed": True, "stopped": "429"})
    assert store.list(OWNER, "active") == []
    assert store.list(OWNER, "closed") == []
    stopped = store.list(OWNER, "stopped")
    assert [w["id"] for w in stopped] == ["w1"]
    assert stopped[0]["stopped"] == "429"
    assert [w["id"] for w in store.list(OWNER, "all")] == ["w1"]


def test_list_order_and_limit(store):
    jira(store, "w3")
    jira(store, "w1")
    jira(store, "w2")
    assert [w["id"] for w in store.list(OWNER, "active")] == ["w1", "w2", "w3"]
    assert [w["id"] for w in store.list(OWNER, "active", limit=2)] == ["w1", "w2"]


def test_events_next_seq_when_empty(store):
    jira(store)
    assert store.events("w1", since=7) == {"events": [], "next_seq": 7, "truncated": False}
    store.record_events("w1", [("k", "a"), ("k", "b")], now=1000)
    last = store.events("w1")["events"][-1]["seq"]
    assert store.events("w1", since=last) == {"events": [], "next_seq": last, "truncated": False}


def test_last_event_at_newest(store):
    jira(store, "w1")
    jira(store, "w2")
    assert store.get("w1")["last_event_at"] is None
    store.record_events("w1", [("k", "a")], now=2000)
    store.record_events("w1", [("k", "b")], now=1500)
    assert store.get("w1")["last_event_at"] == 2000
    assert store.get("w2")["last_event_at"] is None
    assert store.list(OWNER, "active")[0]["last_event_at"] == 2000


def test_wal_mode(store):
    conn = sqlite3.connect(store.path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


def test_report_put_then_get(store):
    received = store.put_report("node-a", {"nginx": True, "java": False}, now=1000)
    assert received == 1000
    got = store.get_report("node-a", now=1030)
    assert got == {"report": {"nginx": True, "java": False}, "received": 1000, "age": 30}


def test_report_upsert_replaces_the_previous_report(store):
    store.put_report("node-a", {"nginx": True}, now=1000)
    store.put_report("node-a", {"java": True}, now=2000)
    got = store.get_report("node-a", now=2000)
    assert got == {"report": {"java": True}, "received": 2000, "age": 0}


def test_report_age_uses_the_fixed_now(store):
    store.put_report("node-b", {"nginx": True}, now=5000)
    assert store.get_report("node-b", now=5299)["age"] == 299
    assert store.get_report("node-b", now=4990)["age"] == -10


def test_report_no_row_is_none(store):
    assert store.get_report("node-a", now=1000) is None


def test_report_stored_with_sorted_keys(store):
    store.put_report("node-a", {"b": True, "a": False}, now=1000)
    with closing(sqlite3.connect(store.path)) as conn:
        text = conn.execute("SELECT report FROM reports WHERE node = ?",
                            ("node-a",)).fetchone()[0]
    assert text == '{"a": false, "b": true}'


def check(name, match=None):
    return {"name": name, "kind": "process", "match": match or name}


def test_node_checks_returns_checks_of_an_active_watch_on_that_node(store):
    store.add("p1", "process", {"node": "node-a", "checks": [check("java")]}, OWNER,
              now=1000)
    assert store.node_checks("node-a", now=1001) == [check("java")]


def test_node_checks_excludes_another_node(store):
    store.add("p1", "process", {"node": "node-b", "checks": [check("java")]},
              OWNER, now=1000)
    assert store.node_checks("node-a", now=1001) == []


def test_node_checks_excludes_a_closed_watch(store):
    store.add("p1", "process", {"node": "node-a", "checks": [check("java")]}, OWNER,
              now=1000)
    store.apply_cursor("p1", {"closed": True})
    assert store.node_checks("node-a", now=1001) == []


def test_node_checks_excludes_a_stopped_watch(store):
    store.add("p1", "process", {"node": "node-a", "checks": [check("java")]}, OWNER,
              now=1000)
    store.apply_cursor("p1", {"stopped": "2026-01-01T00:00:00Z"})
    assert store.node_checks("node-a", now=1001) == []


def test_node_checks_excludes_an_expired_watch(store):
    store.add("p1", "process", {"node": "node-a", "checks": [check("java")]}, OWNER,
              days=1, now=1000)
    assert store.node_checks("node-a", now=1000 + 86400 - 1) == [check("java")]
    assert store.node_checks("node-a", now=1000 + 86400) == []


def test_node_checks_ignores_non_process_watches(store):
    store.add("j1", "jira", {"key": "X-1"}, OWNER, now=1000)
    store.add("j2", "jira", {"node": "node-a", "checks": [check("java")]}, OWNER, now=1000)
    assert store.node_checks("node-a", now=1001) == []


def test_node_checks_deduplicates_a_name_by_lower_watch_id(store):
    store.add("p2", "process", {"node": "node-a", "checks": [check("java", "later")]},
              OWNER, now=1000)
    store.add("p1", "process", {"node": "node-a", "checks": [check("java", "first")]},
              OWNER, now=1000)
    assert store.node_checks("node-a", now=1001) == [check("java", "first")]


def test_node_checks_sorts_by_name(store):
    store.add("p1", "process", {"node": "node-a",
                                "checks": [check("zeta"), check("alpha"), check("mid")]},
              OWNER, now=1000)
    assert [c["name"] for c in store.node_checks("node-a", now=1001)] == [
        "alpha", "mid", "zeta"]


# instructions column

OLD_WATCHES = """CREATE TABLE watches(
    id TEXT PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL, owner TEXT NOT NULL,
    expires INTEGER, cursor TEXT, closed INTEGER NOT NULL DEFAULT 0, stopped TEXT,
    created INTEGER NOT NULL)"""
OLD_INSERT = ("INSERT INTO watches(id, source, target, owner, expires, cursor, closed, stopped, created) "
              "VALUES (?, 'jira', '{\"key\": \"X-1\"}', 'a@node-b', NULL, '{\"n\": 4}', 0, NULL, 1000)")


def test_an_older_store_gains_the_column_and_keeps_its_rows(tmp_path, caplog):
    caplog.set_level("INFO")
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as conn:
        conn.execute(OLD_WATCHES)
        conn.execute(OLD_INSERT, ("old",))
    store = Store(path)
    assert store.get("old")["cursor"] == {"n": 4}
    assert store.get("old")["instructions"] is None
    assert caplog.text.count("store column added: watches.instructions") == 1
    store.add("new", "jira", {"key": "X-2"}, "a@node-b", instructions="do this")
    again = Store(path)
    assert again.get("new")["instructions"] == "do this"
    assert again.poll_set()["new"]["instructions"] == "do this"
    assert again.poll_set()["old"]["instructions"] is None
    assert caplog.text.count("store column added: watches.once") == 1
    assert caplog.text.count("store column added") == 2
    assert again.get("old")["once"] is False and again.poll_set()["new"]["once"] is False


def test_older_code_can_still_write_to_a_store_with_the_column(tmp_path):
    path = str(tmp_path / "new.db")
    store = Store(path)
    with sqlite3.connect(path) as conn:
        conn.execute(OLD_INSERT, ("rolled-back",))
    assert store.get("rolled-back")["instructions"] is None


def _held_store(tmp_path):
    """A store out of WAL, and a connection that holds its write lock, as a second first open does."""
    path = str(tmp_path / "w.db")
    Store(path)
    other = sqlite3.connect(path, isolation_level=None)
    assert other.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    other.execute("BEGIN IMMEDIATE")
    return path, other


def test_a_first_open_tries_wal_again_while_another_open_holds_the_store(tmp_path, monkeypatch):
    path, other = _held_store(tmp_path)
    pauses = []

    def let_go_on_the_third(seconds):
        pauses.append(seconds)
        if len(pauses) == 3:
            other.execute("ROLLBACK")

    monkeypatch.setattr(store_module.time, "sleep", let_go_on_the_third)
    with closing(other):
        Store(path)
        assert pauses == [store_module.WAL_PAUSE_S] * 3
    with closing(sqlite3.connect(path)) as fresh:
        assert fresh.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_a_store_that_stays_locked_is_refused_after_the_last_try(tmp_path, monkeypatch):
    path, other = _held_store(tmp_path)
    pauses = []
    monkeypatch.setattr(store_module.time, "sleep", pauses.append)
    with closing(other), pytest.raises(sqlite3.OperationalError, match="locked"):
        Store(path)
    assert len(pauses) == store_module.WAL_TRIES - 1


def test_another_fault_at_the_wal_switch_is_raised_at_once(monkeypatch):
    class Broken:
        def execute(self, sql):
            raise sqlite3.OperationalError("disk I/O error")

    pauses = []
    monkeypatch.setattr(store_module.time, "sleep", pauses.append)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        store_module._use_wal(Broken())
    assert pauses == []
