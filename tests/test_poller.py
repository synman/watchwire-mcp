import logging
import os
import re
import subprocess
import sys
import threading

import pytest

from watchwire_mcp import poller
from watchwire_mcp.store import Store

OWNER_A = "a@node-b"
OWNER_B = "b@node-a"
APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def real_engine():
    from watchwire_mcp import engine
    return engine


def cursor_line(wid, payload):
    return "CURSOR %s %s" % (wid, real_engine().encode(payload))


GONE = "w404"  # a watch id no store holds


class FakeEngine:
    """Each result is one round. The poller reads each watch on its own, so each call gives the round's lines
    and cursors for the watches it was handed; the first call of a round also gives those for GONE."""

    def __init__(self, *results, hook=None):
        self.results = list(results)
        self.calls = []
        self.hook = hook
        self.rounds = {}
        self.lock = threading.Lock()
        real = real_engine()
        self.decode = real.decode
        self.encode = real.encode

    def poll_watches(self, watches, get_call, now, last, owner=None, transient=None, fails=None):
        self.calls.append({"watches": watches, "get_call": get_call, "now": now, "last": last,
                           "owner": owner, "transient": transient, "fails": fails})
        if self.hook is not None:
            self.hook()
        for wid in watches:
            last[wid] = now
        if not self.results:
            return [], []
        lines, cursors = [], []
        with self.lock:
            for wid in watches:
                nth = self.rounds[wid] = self.rounds.get(wid, -1) + 1
                names = [wid] + ([GONE] if self.rounds.get(GONE, -1) < nth else [])
                self.rounds[GONE] = max(nth, self.rounds.get(GONE, -1))
                result = self.results[min(nth, len(self.results) - 1)]
                lines += [line for line in result[0] if poller.wid_of(line) in names]
                cursors += [cursor for cursor in result[1] if cursor.split(" ")[1] in names]
        return lines, cursors


class FakeWatch:
    def __init__(self, fn=None):
        self.fn = fn
        self.options_calls = []
        self.poll_calls = []

    def watch_transient(self, exc):
        return False

    def watch_call(self, adapter):
        return ("call", adapter)

    def options(self, state):
        self.options_calls.append(state)
        return {name: dict(cfg) for name, cfg in state["chats"].items()}

    def poll_once(self, client, chats, seen=None, gap=2.0, recent=None):
        self.poll_calls.append({"client": client, "chats": chats, "seen": seen, "gap": gap,
                                "recent": recent})
        return self.fn(chats, seen) if self.fn is not None else []


class Sender:
    def __init__(self, result=True):
        self.result = result
        self.sent = []

    def __call__(self, owner, body):
        self.sent.append((owner, body))
        return self.result[owner] if isinstance(self.result, dict) else self.result


class FakeRun:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr
        self.calls = []
        self.kwargs = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        self.kwargs.append(kwargs)
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def make(store, send, engine=None, watch=None, now=1000, chat_client=None):
    clock = now if callable(now) else (lambda: now)
    return poller.Poller(store, send, clock=clock, engine=engine or FakeEngine(),
                         watch=watch or FakeWatch(),
                         chat_client=chat_client or (lambda: object()))


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "watchwire.db"))


def test_two_owners_in_one_loop(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    store.add("w2", "jira", {"key": "X-2"}, OWNER_B, now=1000)
    eng = FakeEngine(
        (["NEW w1 src=jira :: a", "NEW w2 src=jira :: b"],
         [cursor_line("w1", {"cursor": {"n": 1}}), cursor_line("w2", {"cursor": {"n": 2}})]))
    sender = Sender(True)
    p = make(store, sender, engine=eng)
    assert p.step() == [OWNER_A, OWNER_B]
    assert [owner for owner, _ in sender.sent] == [OWNER_A, OWNER_B]
    bodies = dict(sender.sent)
    assert "NEW w1 src=jira :: a" in bodies[OWNER_A]
    assert "NEW w2" not in bodies[OWNER_A]
    assert "NEW w2 src=jira :: b" in bodies[OWNER_B]
    assert "NEW w1" not in bodies[OWNER_B]
    assert store.get("w1")["cursor"] == {"n": 1}
    assert store.get("w2")["cursor"] == {"n": 2}
    assert len(store.events("w1")["events"]) == 1
    assert len(store.events("w2")["events"]) == 1


def test_a_key_masked_in_the_wake_is_masked_in_the_stored_event(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    key = "Ab1" * 16
    sender = Sender(True)
    make(store, sender, engine=FakeEngine((["NEW w1 src=jira :: key %s here" % key], []))).step()
    stored = store.events("w1")["events"][0]["summary"]
    assert key not in stored and stored in sender.sent[0][1]


def test_one_wake_per_owner(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    store.add("w3", "jira", {"key": "X-3"}, OWNER_A, now=1000)
    eng = FakeEngine(
        (["NEW w1 src=jira :: first", "NEW w3 src=jira :: third"],
         [cursor_line("w1", {"cursor": {"n": 1}}), cursor_line("w3", {"cursor": {"n": 3}})]))
    sender = Sender(True)
    make(store, sender, engine=eng).step()
    assert len(sender.sent) == 1
    owner, body = sender.sent[0]
    assert owner == OWNER_A
    assert "NEW w1 src=jira :: first" in body
    assert "NEW w3 src=jira :: third" in body


def test_failed_send_keeps_cursor_and_retries(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    store.add("w2", "jira", {"key": "X-2"}, OWNER_B, now=1000)
    eng = FakeEngine(
        (["NEW w1 src=jira :: a", "NEW w2 src=jira :: b"],
         [cursor_line("w1", {"cursor": {"n": 1}}), cursor_line("w2", {"cursor": {"n": 2}})]))
    sender = Sender({OWNER_A: False, OWNER_B: True})
    p = make(store, sender, engine=eng)
    assert p.step() == [OWNER_B]
    assert store.get("w1")["cursor"] is None
    assert store.events("w1")["events"] == []
    assert "w1" not in p.last
    assert store.get("w2")["cursor"] == {"n": 2}

    sender.result = True
    assert p.step() == [OWNER_A, OWNER_B]
    assert store.get("w1")["cursor"] == {"n": 1}
    assert len(store.events("w1")["events"]) == 1


def test_cursor_only_saves_without_send(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    eng = FakeEngine(([], [cursor_line("w1", {"cursor": {"n": 1}})]))
    sender = Sender(True)
    assert make(store, sender, engine=eng).step() == []
    assert sender.sent == []
    assert store.get("w1")["cursor"] == {"n": 1}


def test_closed_watch_leaves_poll_set(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    eng = FakeEngine(
        (["CLOSED w1 src=jira :: x"],
         [cursor_line("w1", {"cursor": {"n": 1}, "closed": True})]))
    sender = Sender(True)
    p = make(store, sender, engine=eng)
    assert p.step() == [OWNER_A]
    assert store.get("w1")["closed"] is True
    p.step()
    assert len(eng.calls) == 1


def test_stopped_watch_is_saved(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    eng = FakeEngine(
        (["STOPPED w1 src=jira :: x"],
         [cursor_line("w1", {"cursor": None, "stopped": "429"})]))
    sender = Sender(True)
    assert make(store, sender, engine=eng).step() == [OWNER_A]
    assert store.get("w1")["stopped"] == "429"


def test_engine_call_and_stale_ids_dropped(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    eng = FakeEngine(([], []))
    watch = FakeWatch()
    p = make(store, Sender(True), engine=eng, watch=watch)
    p.last["gone"] = 5
    p.fails["gone"] = 2
    p.seen["gone"] = 3
    p.step()
    assert "gone" not in p.last
    assert "gone" not in p.fails
    assert "gone" not in p.seen
    call = eng.calls[0]
    assert call["last"] is p.last
    assert call["fails"] is p.fails
    assert call["transient"] == watch.watch_transient
    assert call["owner"] is None


def test_unattributed_line_dropped(store, caplog):
    caplog.set_level(logging.WARNING)
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    eng = FakeEngine((["NEW w404 src=jira :: secret-line-text"], []))
    sender = Sender(True)
    assert make(store, sender, engine=eng).step() == []
    assert sender.sent == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "secret-line-text" not in caplog.text


def test_wid_of_forms():
    for line in ("NEW w1 src=jira :: t", "CLOSED w1 src=jira :: t",
                 "EXPIRED w1 src=jira :: t", "STOPPED w1 src=jira :: t",
                 "MEMBER w1 id=1 ts=t type=x :: t", "CAPPED w1: 20 messages in one read",
                 "FLAG urgent w1 id=7"):
        assert poller.wid_of(line) == "w1"
    for line in ("CURSOR w1 abc", "NOTE x", "NEW", ""):
        assert poller.wid_of(line) is None


def test_watch_removed_mid_step_is_skipped(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    eng = FakeEngine(
        (["NEW w1 src=jira :: a"], [cursor_line("w1", {"cursor": {"n": 1}})]),
        hook=lambda: store.remove("w1", OWNER_A))
    sender = Sender(True)
    assert make(store, sender, engine=eng).step() == [OWNER_A]
    assert sender.sent[0][0] == OWNER_A


def test_chat_first_poll_sets_cursor_silently(store):
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    watch = FakeWatch()
    sender = Sender(True)
    make(store, sender, watch=watch, now=1000).step()
    assert store.get("w9")["cursor"] == {"last_seen_ms": 1000 * 1000}
    assert watch.poll_calls == []
    assert sender.sent == []


def chat_ending(store, days=1):
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, days=days, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 5}})
    return store.get("w9")["expires"]


def test_chat_past_its_end_time_wakes_once_and_closes(store):
    end = chat_ending(store)
    watch, sender = FakeWatch(), Sender(True)
    p = make(store, sender, watch=watch, now=end)
    assert p.step() == [OWNER_A]
    assert "EXPIRED w9 src=chat :: watch ended at its end time" in sender.sent[0][1]
    assert watch.poll_calls == []
    held = store.get("w9")
    assert held["closed"] and held["cursor"] == {"last_seen_ms": 5}
    assert p.step() == []
    assert len(sender.sent) == 1


def test_chat_before_its_end_time_is_still_read(store):
    end = chat_ending(store)
    watch, sender = FakeWatch(), Sender(True)
    make(store, sender, watch=watch, now=end - 1).step()
    assert len(watch.poll_calls) == 1
    assert not store.get("w9")["closed"]


def test_expired_chat_stays_open_until_its_wake_is_sent(store):
    end = chat_ending(store)
    make(store, Sender(False), now=end).step()
    assert not store.get("w9")["closed"]


def test_chat_hit_wakes_and_advances_cursor(store):
    store.add("w9", "chat", {"id": "19:x", "match": "x", "operator_ids": ["o1"]},
              OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})

    def hit(chats, seen):
        seen["w9"] = 2000
        return ["NEW w9 id=2000 ts=t type=Text from=p :: hi"]

    watch = FakeWatch(hit)
    sender = Sender(True)
    assert make(store, sender, watch=watch).step() == [OWNER_A]
    assert sender.sent[0][0] == OWNER_A
    assert store.get("w9")["cursor"] == {"last_seen_ms": 2000}
    cfg = watch.options_calls[0]["chats"]["w9"]
    assert cfg["id"] == "19:x"
    assert cfg["last_seen_ms"] == 1000
    assert cfg["match"] == "x"
    assert watch.options_calls[0]["operator_ids"] == ["o1"]
    assert watch.poll_calls[0]["gap"] == 0


def test_chat_failed_send_rereads(store):
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})

    def hit(chats, seen):
        seen["w9"] = 2000
        return ["NEW w9 id=2000 ts=t type=Text from=p :: hi"]

    p = make(store, Sender(False), watch=FakeWatch(hit))
    assert p.step() == []
    assert store.get("w9")["cursor"] == {"last_seen_ms": 1000}
    assert "w9" not in p.seen


def test_chat_failed_send_forgets_repeat_text(store):
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})

    def hit(chats, seen):
        fake.poll_calls[-1]["recent"]["w9"] = {"hi": 2000}
        seen["w9"] = 2000
        return ["NEW w9 id=2000 ts=t type=Text from=p :: hi"]

    fake = FakeWatch(hit)
    p = make(store, Sender(False), watch=fake)
    assert p.step() == []
    assert fake.poll_calls[0]["recent"] is p.recent
    assert "w9" not in p.recent


def test_chat_unmatched_message_advances_cursor(store):
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})

    def silent(chats, seen):
        seen["w9"] = 3000
        return []

    sender = Sender(True)
    assert make(store, sender, watch=FakeWatch(silent)).step() == []
    assert sender.sent == []
    assert store.get("w9")["cursor"] == {"last_seen_ms": 3000}


def test_chat_poll_seconds_gates_reads(store):
    store.add("w9", "chat", {"id": "19:x", "poll_seconds": 120}, OWNER_A, now=1000)
    store.add("w8", "chat", {"id": "19:y"}, OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})
    store.apply_cursor("w8", {"cursor": {"last_seen_ms": 1000}})
    clock = [1000]
    watch = FakeWatch()
    p = make(store, Sender(True), watch=watch, now=lambda: clock[0])
    reads = []
    for t in (1000, 1060, 1120):
        clock[0] = t
        before = len(watch.poll_calls)
        p.step()
        for call in watch.poll_calls[before:]:
            for wid in call["chats"]:
                reads.append((t, wid))
    assert sorted(reads) == [(1000, "w8"), (1000, "w9"), (1060, "w8"),
                             (1120, "w8"), (1120, "w9")]


def test_chat_error_skips_without_moving_cursor(store, caplog):
    caplog.set_level(logging.WARNING)
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})

    def boom(chats, seen):
        raise RuntimeError("secret text")

    made = []

    def factory():
        made.append(1)
        return object()

    clock = [1000]
    p = make(store, Sender(True), watch=FakeWatch(boom), now=lambda: clock[0],
             chat_client=factory)
    p.step()
    assert store.get("w9")["cursor"] == {"last_seen_ms": 1000}
    assert "RuntimeError" in caplog.text
    assert "w9" in caplog.text
    assert "secret text" not in caplog.text
    clock[0] = 1060
    p.step()
    assert len(made) == 2
    assert store.get("w9")["cursor"] == {"last_seen_ms": 1000}


def test_chat_lines_join_the_owner_wake(store):
    store.add("w8", "chat", {"id": "19:y"}, OWNER_A, now=1000)
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    store.apply_cursor("w8", {"cursor": {"last_seen_ms": 1000}})
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})

    def hit(chats, seen):
        out = []
        for wid in chats:
            seen[wid] = 2000
            out.append("NEW %s id=2000 ts=t type=Text from=p :: hi %s" % (wid, wid))
        return out

    sender = Sender(True)
    assert make(store, sender, watch=FakeWatch(hit)).step() == [OWNER_A]
    assert len(sender.sent) == 1
    body = sender.sent[0][1]
    assert "hi w8" in body
    assert "hi w9" in body


def test_run_survives_step_errors(caplog):
    caplog.set_level(logging.WARNING)

    class Stop:
        def __init__(self):
            self.waits = 0

        def is_set(self):
            return self.waits >= 3

        def wait(self, seconds):
            self.waits += 1

    p = make(None, Sender(True))
    calls = []

    def step():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return []

    p.step = step
    stop = Stop()
    assert p.run(stop) is None
    assert len(calls) == 3
    assert "RuntimeError" in caplog.text


def test_paged_call_merges_list_pages():
    run = FakeRun(stdout="[1,2][3]")
    assert poller.paged_call("repos/x/pulls/1/comments", {}, run=run) == [1, 2, 3]
    assert run.calls == [["gh", "api", "--paginate", "repos/x/pulls/1/comments"]]


def test_paged_call_other_shapes():
    assert poller.paged_call("t", {}, run=FakeRun(
        stdout='{"check_runs":[1]}{"check_runs":[2]}')) == {"check_runs": [1, 2]}
    assert poller.paged_call("t", {}, run=FakeRun(stdout='{"a":1}')) == {"a": 1}
    assert poller.paged_call("t", {}, run=FakeRun(stdout="")) == []


def test_paged_call_failure_raises():
    run = FakeRun(stdout="", returncode=1, stderr="HTTP 404 gone")
    with pytest.raises(RuntimeError) as info:
        poller.paged_call("repos/x/pulls/1/comments", {}, run=run)
    assert "repos/x/pulls/1/comments" in str(info.value)
    assert "HTTP 404 gone" in str(info.value)


def test_patch_github_replaces_default_call(monkeypatch):
    from watchwire_mcp.adapters import github
    monkeypatch.setattr(github, "default_call", github.default_call)
    poller.patch_github()
    assert github.default_call is poller.paged_call


def test_start_runtime_sets_bearer_and_no_proxy(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_PUBLIC_HOST", "watch.example.test")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("no_proxy", "a.b,localhost")
    from watchwire_mcp import mcpcall
    monkeypatch.setattr(mcpcall, "_bearer", mcpcall._bearer)
    poller.start_runtime(lambda: "tok-1")
    assert mcpcall._bearer() == {"Authorization": "Bearer tok-1"}
    assert os.environ["NO_PROXY"] == "localhost,watch.example.test"
    assert os.environ["no_proxy"] == "a.b,localhost,watch.example.test"
    poller.start_runtime(lambda: "tok-1")
    assert os.environ["NO_PROXY"] == "localhost,watch.example.test"
    assert os.environ["no_proxy"] == "a.b,localhost,watch.example.test"


def test_start_runtime_leaves_no_proxy_alone_without_public_host(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_PUBLIC_HOST", raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("no_proxy", "a.b")
    from watchwire_mcp import mcpcall
    monkeypatch.setattr(mcpcall, "_bearer", mcpcall._bearer)
    poller.start_runtime(lambda: "tok-1")
    assert os.environ["NO_PROXY"] == "localhost"
    assert os.environ["no_proxy"] == "a.b"


def test_start_runtime_fails_closed_without_token(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    from watchwire_mcp import mcpcall
    monkeypatch.setattr(mcpcall, "_bearer", mcpcall._bearer)
    for token in (lambda: "", lambda: None):
        poller.start_runtime(token)
        with pytest.raises(RuntimeError, match="admin token unavailable"):
            mcpcall._bearer()


def test_import_is_lazy():
    code = (
        "import sys; sys.path.insert(0, %r); import watchwire_mcp.poller; "
        "print(any(m in sys.modules for m in ('watchwire_mcp.engine', 'watchwire_mcp.watch', 'watchwire_mcp.mcpcall')))"
    ) % APP
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True,
                          text=True, cwd=APP)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False"


def test_default_chat_client_is_the_az_teams_mount_client(store, monkeypatch):
    from watchwire_mcp import mcpcall
    sentinel = object()
    mounts = []

    def client_for(mount):
        mounts.append(mount)
        return sentinel

    monkeypatch.setattr(mcpcall, "client_for", client_for)
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})
    watch = FakeWatch()
    p = poller.Poller(store, Sender(True), clock=lambda: 1000, engine=FakeEngine(), watch=watch)
    p.step()
    assert len(watch.poll_calls) == 1
    assert watch.poll_calls[0]["client"] is sentinel
    assert mounts == ["az-teams-mcp"]


def test_given_chat_client_factory_is_used(store):
    sentinel = object()

    def factory():
        return sentinel

    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})
    watch = FakeWatch()
    p = poller.Poller(store, Sender(True), clock=lambda: 1000, engine=FakeEngine(), watch=watch,
                      chat_client=factory)
    assert p.chat_client is factory
    p.step()
    assert watch.poll_calls[0]["client"] is sentinel


def test_default_call_for_is_watch_watch_call(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    eng = FakeEngine(([], []))
    watch = FakeWatch()
    p = poller.Poller(store, Sender(True), clock=lambda: 1000, engine=eng, watch=watch)
    p.step()
    assert eng.calls[0]["get_call"] == watch.watch_call


def test_first_chat_poll_gates_next_read_by_poll_seconds(store):
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    clock = [1000]
    watch = FakeWatch()
    p = make(store, Sender(True), watch=watch, now=lambda: clock[0])
    p.step()
    clock[0] = 1030
    p.step()
    assert watch.poll_calls == []
    clock[0] = 1060
    p.step()
    assert len(watch.poll_calls) == 1


def test_failed_chat_read_after_seen_advance_drops_seen(store, caplog):
    caplog.set_level(logging.WARNING)
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})

    def advance_then_raise(chats, seen):
        seen["w9"] = 2000
        raise RuntimeError("secret text")

    p = make(store, Sender(True), watch=FakeWatch(advance_then_raise))
    assert p.step() == []
    assert "w9" not in p.seen
    assert store.get("w9")["cursor"] == {"last_seen_ms": 1000}
    assert "secret text" not in caplog.text


def test_events_hold_only_own_lines_with_kind(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    store.add("w3", "jira", {"key": "X-3"}, OWNER_A, now=1000)
    line1 = "NEW w1 src=jira :: first"
    line3 = "NEW w3 src=jira :: third"
    eng = FakeEngine(
        ([line1, line3],
         [cursor_line("w1", {"cursor": {"n": 1}}), cursor_line("w3", {"cursor": {"n": 3}})]))
    make(store, Sender(True), engine=eng).step()
    for wid, line in (("w1", line1), ("w3", line3)):
        events = store.events(wid)["events"]
        assert len(events) == 1
        assert events[0]["kind"] == "NEW"
        assert events[0]["summary"] == line


def test_only_non_chat_watches_reach_poll_watches(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    eng = FakeEngine(([], []))
    make(store, Sender(True), engine=eng).step()
    assert set(eng.calls[0]["watches"]) == {"w1"}


def test_paged_call_run_kwargs_and_stderr_cut():
    run = FakeRun(stdout="", returncode=1, stderr="x" * 300)
    with pytest.raises(RuntimeError) as info:
        poller.paged_call("t", {}, run=run)
    assert run.kwargs == [{"capture_output": True, "text": True, "timeout": 60}]
    assert str(info.value).count("x") == 200


def test_paged_call_reads_newline_separated_pages():
    assert poller.paged_call("repos/x", {}, run=FakeRun(stdout="[1,2]\n[3]")) == [1, 2, 3]


def test_cursor_for_unknown_watch_dropped_with_one_warning(store, caplog):
    caplog.set_level(logging.WARNING)
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    store.add("w2", "jira", {"key": "X-2"}, OWNER_B, now=1000)
    unknown = cursor_line("w404", {"cursor": {"n": 9}})
    encoded = unknown.split(" ", 2)[2]
    eng = FakeEngine(
        (["NEW w1 src=jira :: a", "NEW w2 src=jira :: b"],
         [unknown, cursor_line("w2", {"cursor": {"n": 2}})]))
    sender = Sender(True)
    assert make(store, sender, engine=eng).step() == [OWNER_A, OWNER_B]
    assert [owner for owner, _ in sender.sent] == [OWNER_A, OWNER_B]
    assert store.get("w2")["cursor"] == {"n": 2}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "CURSOR" not in caplog.text
    assert "w404" not in caplog.text
    assert encoded not in caplog.text


def test_undecodable_cursor_dropped_with_one_warning(store, caplog):
    caplog.set_level(logging.WARNING)
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    store.add("w2", "jira", {"key": "X-2"}, OWNER_B, now=1000)
    eng = FakeEngine(
        (["NEW w1 src=jira :: a", "NEW w2 src=jira :: b"],
         ["CURSOR w1 a", cursor_line("w2", {"cursor": {"n": 2}})]))
    with pytest.raises(Exception):
        eng.decode("a")
    sender = Sender(True)
    assert make(store, sender, engine=eng).step() == [OWNER_A, OWNER_B]
    assert [owner for owner, _ in sender.sent] == [OWNER_A, OWNER_B]
    assert store.get("w1")["cursor"] is None
    assert store.get("w2")["cursor"] == {"n": 2}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "CURSOR" not in caplog.text


def test_default_engine_and_watch_are_the_package_modules(store):
    from watchwire_mcp import engine, watch
    p = poller.Poller(store, Sender(True))
    assert p.engine is engine
    assert p.watch is watch


def test_patch_process_reads_the_stored_report_with_age(tmp_path, monkeypatch):
    from watchwire_mcp.adapters import process
    monkeypatch.setattr(process, "default_call", process.default_call)
    store = Store(str(tmp_path / "p.db"))
    store.put_report("node-a", {"nginx": True}, now=1000)
    poller.patch_process(store, clock=lambda: 1120.9)
    assert process.default_call("report", {"node": "node-a"}) == {
        "report": {"nginx": True}, "received": 1000, "age": 120}
    assert process.default_call("report", {"node": "node-b"}) is None


def test_unparseable_stored_chat_target_stops_only_its_own_watch(store):
    from watchwire_mcp import watch as real_watch
    store.add("bad", "chat", {"id": "19:x", "match": "("}, OWNER_A, now=1000)
    store.add("good", "chat", {"id": "19:y"}, OWNER_B, now=1000)
    for wid in ("bad", "good"):
        store.apply_cursor(wid, {"cursor": {"last_seen_ms": 1000}})

    class Client:
        def call(self, tool, args):
            return {"messages": [{"id": "5000", "ts": "t", "type": "RichText/Html",
                                  "sender": "s", "text": "hello there"}]}

    send = Sender(True)
    p = make(store, send, engine=real_engine(), watch=real_watch, chat_client=lambda: Client())
    p.step()
    assert store.get("bad")["stopped"] == "bad target"
    assert store.get("good")["stopped"] is None
    bodies = dict(send.sent)
    # re.error is named PatternError from Python 3.13; the wake carries the class name either way.
    assert ("STOPPED bad src=chat :: target unusable (%s), re-add it" % re.error.__name__) in bodies[OWNER_A]
    assert "NEW good id=5000" in bodies[OWNER_B]


# instructions

def test_a_wake_carries_only_the_instructions_of_the_watches_that_fired(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000, instructions="one")
    store.add("w2", "jira", {"key": "X-2"}, OWNER_A, now=1000, instructions="two")
    store.add("w3", "jira", {"key": "X-3"}, OWNER_A, now=1000)
    store.add("w4", "jira", {"key": "X-4"}, OWNER_B, now=1000, instructions="four")
    eng = FakeEngine((["NEW w1 src=jira :: a", "NEW w3 src=jira :: c", "NEW w4 src=jira :: d"], []))
    sender = Sender(True)
    make(store, sender, engine=eng).step()
    bodies = dict(sender.sent)
    assert "| one" in bodies[OWNER_A]
    assert "two" not in bodies[OWNER_A] and "four" not in bodies[OWNER_A]
    assert "INSTRUCTIONS for w3" not in bodies[OWNER_A]
    assert "| four" in bodies[OWNER_B] and "| one" not in bodies[OWNER_B]


def test_instructions_are_not_stored_as_events(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000, instructions="NEW w1 src=jira :: not an event")
    make(store, Sender(True), engine=FakeEngine((["NEW w1 src=jira :: a"], []))).step()
    assert [e["summary"] for e in store.events("w1")["events"]] == ["NEW w1 src=jira :: a"]


def test_a_chat_wake_carries_its_instructions(store):
    store.add("c1", "chat", {"id": "19:x@thread.v2"}, OWNER_A, now=1000, instructions="read the link")
    watch = FakeWatch(lambda chats, seen: ["NEW c1 id=5 ts= type=text from=Sam :: hello"])
    sender = Sender(True)
    clock = iter([1000, 2000])
    p = make(store, sender, watch=watch, now=lambda: next(clock))
    p.step()
    assert sender.sent == []
    p.step()
    assert "| read the link\nNEW c1 id=5" in sender.sent[0][1]


def test_a_chat_target_hands_skip_openings_to_the_poll(store):
    from watchwire_mcp import watch as real_watch
    store.add("c1", "chat", {"id": "19:x@thread.v2", "skip_openings": ["[routing]"]}, OWNER_A, now=1000)

    class Client:
        def call(self, tool, args):
            return {"messages": [{"id": "1000001", "text": "[routing] mine"}, {"id": "1000002", "text": "theirs"}]}

    sender = Sender(True)
    clock = iter([1000, 2000])
    p = make(store, sender, watch=real_watch, now=lambda: next(clock), chat_client=Client)
    p.step()
    p.step()
    assert "theirs" in sender.sent[0][1] and "mine" not in sender.sent[0][1]


class SlowEngine(FakeEngine):
    """Holds the read of one watch until released."""

    def __init__(self, slow, *results):
        super().__init__(*results)
        self.slow = slow
        self.release = threading.Event()

    def poll_watches(self, watches, *args, **kwargs):
        if self.slow in watches:
            assert self.release.wait(30)
        return super().poll_watches(watches, *args, **kwargs)

    def reads_of(self, wid):
        return len([call for call in self.calls if wid in call["watches"]])


def two_watches(store):
    store.add("w1", "jira", {"key": "X-1"}, OWNER_A, now=1000)
    store.add("w2", "jira", {"key": "X-2"}, OWNER_B, now=1000)
    return SlowEngine("w1", (["NEW w1 src=jira :: a", "NEW w2 src=jira :: b"],
                             [cursor_line("w1", {"cursor": {"n": 1}}), cursor_line("w2", {"cursor": {"n": 2}})]),
                      ([], []))


def finish(p, wid):
    p._flying[wid][1].result(timeout=30)


def test_a_slow_read_never_holds_up_another_owner(store, monkeypatch):
    monkeypatch.setattr(poller, "ROUND_SECONDS", 0.2)
    eng = two_watches(store)
    p = make(store, Sender(True), engine=eng)
    try:
        assert p.step() == [OWNER_B]
        assert store.get("w1")["cursor"] is None
        assert p.step() == []
    finally:
        eng.release.set()
    finish(p, "w1")
    assert eng.reads_of("w1") == 1
    assert p.step() == [OWNER_A]
    assert store.get("w1")["cursor"] == {"n": 1}


def test_a_later_round_does_not_wait_again_for_a_hung_read(store, monkeypatch):
    waits = []
    real = poller.concurrent.futures.wait
    monkeypatch.setattr(poller, "ROUND_SECONDS", 0.2)
    monkeypatch.setattr(poller.concurrent.futures, "wait",
                        lambda reads, timeout: waits.append(len(reads)) or real(reads, timeout=timeout))
    eng = two_watches(store)
    p = make(store, Sender(True), engine=eng)
    try:
        p.step()
        p.step()
    finally:
        eng.release.set()
    assert waits == [2, 1]


def test_an_answer_for_a_replaced_watch_is_dropped(store, monkeypatch):
    monkeypatch.setattr(poller, "ROUND_SECONDS", 0.2)
    eng = two_watches(store)
    sender = Sender(True)
    p = make(store, sender, engine=eng)
    try:
        p.step()
        store.remove("w1", OWNER_A)
        store.add("w1", "jira", {"key": "OTHER-1"}, OWNER_A, now=1000)
    finally:
        eng.release.set()
    finish(p, "w1")
    assert p.step() == []
    assert store.get("w1")["cursor"] is None
    assert [owner for owner, _ in sender.sent] == [OWNER_B]


def test_a_chat_still_being_read_keeps_its_cursor_until_its_line_is_sent(store, monkeypatch):
    monkeypatch.setattr(poller, "ROUND_SECONDS", 0.2)
    store.add("w9", "chat", {"id": "19:x"}, OWNER_A, now=1000)
    store.apply_cursor("w9", {"cursor": {"last_seen_ms": 1000}})
    seen_raised, release = threading.Event(), threading.Event()

    def read(chats, seen):
        seen["w9"] = 2000
        seen_raised.set()
        assert release.wait(30)
        return ["NEW w9 id=2000 ts= type=Text from=x :: hi"]

    p = make(store, Sender(True), watch=FakeWatch(read))
    try:
        assert p.step() == []
        assert seen_raised.wait(30)
        assert store.get("w9")["cursor"] == {"last_seen_ms": 1000}
    finally:
        release.set()
    finish(p, "w9")
    assert p.step() == [OWNER_A]
    assert store.get("w9")["cursor"] == {"last_seen_ms": 2000}


def test_chats_are_read_side_by_side_and_leave_the_records_room(store):
    for n in range(poller.CHAT_READERS):
        store.add("c%d" % n, "chat", {"id": "19:%d" % n}, OWNER_A, now=1000)
        store.apply_cursor("c%d" % n, {"cursor": {"last_seen_ms": 1000}})
    store.add("w1", "jira", {"key": "X-1"}, OWNER_B, now=1000)
    together = threading.Barrier(poller.CHAT_READERS + 1, timeout=30)
    eng = FakeEngine(([], []), hook=together.wait)

    def read(chats, seen):
        together.wait()
        return []

    p = make(store, Sender(True), engine=eng, watch=FakeWatch(read))
    p.step()
    assert not together.broken and not p._flying
