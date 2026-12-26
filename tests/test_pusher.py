import ast
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid

import log_checks
import pytest

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(APP, "pusher"))

import watch_push  # noqa: E402
from watchwire_mcp import checks  # noqa: E402


def done(code, stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout)


class FakeClient:
    instances = []
    error = None
    answer = {"stored": {}, "checks": []}

    def __init__(self, url):
        self.url = url
        self.calls = []
        FakeClient.instances.append(self)

    def call(self, tool, args):
        self.calls.append((tool, args))
        if FakeClient.error is not None:
            raise FakeClient.error
        return FakeClient.answer


@pytest.fixture(autouse=True)
def reset_fake_client():
    FakeClient.instances = []
    FakeClient.error = None
    FakeClient.answer = {"stored": {}, "checks": []}


def tmux(name, session="s"):
    return {"name": name, "kind": "tmux_session", "session": session}


def answer(*checks):
    return {"stored": {"node": "node-a"}, "checks": list(checks)}


def config(**overrides):
    data = {"node": "node-a", "url": "u", "interval": 60, "bad_checks": 2}
    data.update(overrides)
    return data


def new_state():
    return watch_push.new_state()


def test_a_new_pusher_starts_with_no_checks_fail_counts_or_baselines():
    assert watch_push.new_state() == {"checks": [], "fails": {}, "unread": {}, "baselines": {}, "pushed": False,
                                      "settled": set()}


def write_json(tmp_path, name, data):
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return str(path)


def write_config(tmp_path, **overrides):
    data = {"node": "node-a", "url": "https://example.invalid/watchwire-mcp"}
    data.update(overrides)
    return write_json(tmp_path, "pusher.json", data)


def run_ok(args, **kw):
    return done(0)


def run_fail(args, **kw):
    return done(1)


def test_tmux_true_and_false_use_argument_list():
    seen = []

    def run_seen(args, **kw):
        seen.append(args)
        return done(0)

    assert watch_push.tmux_session("agent-a", run=run_seen) is True
    assert seen == [["tmux", "has-session", "-t", "agent-a"]]
    assert watch_push.tmux_session("agent-a", run=lambda a, **k: done(1)) is False


def test_tmux_missing_binary_is_unread():
    def run_missing(args, **kw):
        raise FileNotFoundError("tmux")

    assert watch_push.tmux_session("agent-a", run=run_missing) is None


def test_process_true_false_and_self_exclusion():
    own = os.getpid()
    out = "%d python watch_push.py --config x\n4242 /usr/bin/node worker-match\n" % own
    assert watch_push.process("worker-match", run=lambda a, **k: done(0, out), self_pid=own) is True
    assert watch_push.process("absent-proc", run=lambda a, **k: done(0, out), self_pid=own) is False


def test_process_excludes_own_pid_and_ps_call():
    own = 999
    out = "%d python watch_push.py needle\n%d ps -axo pid=,command= needle\n" % (own, 1000)
    assert watch_push.process("needle", run=lambda a, **k: done(0, out), self_pid=own) is False


def test_process_ps_failure_is_unread():
    assert watch_push.process("x", run=lambda a, **k: done(1, "4242 x\n")) is None


def test_a_ps_ended_by_a_signal_is_unread():
    assert watch_push.process("x", run=lambda a, **k: done(-9, "")) is None


def test_heartbeat_true_false_and_missing(tmp_path):
    path = tmp_path / "hb.json"
    path.write_text("{}")
    mtime = os.path.getmtime(path)
    assert watch_push.heartbeat_file(str(path), 300, now=lambda: mtime + 10) is True
    assert watch_push.heartbeat_file(str(path), 300, now=lambda: mtime + 301) is False
    assert watch_push.heartbeat_file(str(tmp_path / "none"), 300, now=lambda: mtime) is False


def test_debounce_two_failures_flip_and_one_pass_resets():
    fails = {}
    assert watch_push.debounce(fails, "n", False, 2) is True
    assert watch_push.debounce(fails, "n", False, 2) is False
    assert watch_push.debounce(fails, "n", True, 2) is True
    assert watch_push.debounce(fails, "n", False, 2) is True


def test_first_cycle_pushes_empty_report_and_stores_returned_list():
    state = new_state()
    FakeClient.answer = answer(tmux("agent-a"))
    report = watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert report == {}
    assert FakeClient.instances[-1].calls == [
        ("watch_report", {"node": "node-a", "report": {}, "confirmed": True})
    ]
    assert state["checks"] == [tmux("agent-a")]


def test_next_cycle_runs_the_returned_checks_and_reports_them():
    state = new_state()
    FakeClient.answer = answer(tmux("agent-a"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    report = watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert report == {"agent-a": True}
    assert FakeClient.instances[-1].calls[-1] == (
        "watch_report", {"node": "node-a", "report": {"agent-a": True}, "confirmed": True})


def test_changed_returned_list_is_used_on_the_following_cycle():
    state = new_state()
    FakeClient.answer = answer(tmux("agent-a"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    FakeClient.answer = answer(tmux("other"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    report = watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert report == {"other": True}


def test_failed_push_keeps_previous_list(caplog):
    caplog.set_level(logging.INFO)
    state = {"checks": [tmux("agent-a")], "fails": {}}
    FakeClient.error = OSError("down")
    report = watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert report == {"agent-a": True}
    assert state["checks"] == [tmux("agent-a")]
    assert "pushed=False" in caplog.text
    assert watch_push.push("n", "u", {}, client_factory=FakeClient) is None


def test_non_list_checks_answer_keeps_old_list(caplog):
    caplog.set_level(logging.INFO)
    state = {"checks": [tmux("agent-a")], "fails": {}}
    FakeClient.answer = {"stored": {}, "checks": "not a list"}
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert state["checks"] == [tmux("agent-a")]
    assert "bad check list from service" in caplog.text


def test_empty_returned_list_gives_empty_report():
    state = new_state()
    FakeClient.answer = answer(tmux("agent-a"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    FakeClient.answer = answer()
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    report = watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert report == {}
    assert state["checks"] == []


def test_returned_check_with_bad_shape_and_good_name_is_false_without_debounce():
    state = new_state()
    FakeClient.answer = answer({"name": "weird", "kind": "tmux_session"})
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    report = watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert report == {"weird": False}
    assert "weird" not in state["fails"]


def test_returned_item_with_no_usable_name_is_skipped(caplog):
    caplog.set_level(logging.INFO)
    state = new_state()
    FakeClient.answer = answer({"kind": "tmux_session", "session": "s"},
                               {"name": "bad name!", "kind": "tmux_session", "session": "s"},
                               tmux("ok"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert [check["name"] for check in state["checks"]] == ["ok"]
    assert "skipped 2 check items with no usable name" in caplog.text


def test_names_leaving_the_list_drop_their_debounce_count():
    state = {"checks": [tmux("agent-a"), tmux("gone")], "fails": {"gone": 1}}
    FakeClient.answer = answer(tmux("agent-a"))
    watch_push.run_cycle(config(), state, run=run_fail, client_factory=FakeClient)
    assert "gone" not in state["fails"]
    assert [check["name"] for check in state["checks"]] == ["agent-a"]


def test_debounce_still_needs_two_failures_for_a_runnable_check():
    state = {"checks": [tmux("agent-a")], "fails": {}}
    FakeClient.answer = answer(tmux("agent-a"))
    first = watch_push.run_cycle(config(), state, run=run_fail, client_factory=FakeClient)
    second = watch_push.run_cycle(config(), state, run=run_fail, client_factory=FakeClient)
    assert first == {}
    assert second == {"agent-a": False}


def test_a_settled_up_name_holds_through_one_failure():
    state = new_state()
    state["checks"] = [tmux("agent-a")]
    FakeClient.answer = answer(tmux("agent-a"))
    assert watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient) == {"agent-a": True}
    assert state["settled"] == {"agent-a"}
    assert watch_push.run_cycle(config(), state, run=run_fail, client_factory=FakeClient) == {"agent-a": True}
    assert watch_push.run_cycle(config(), state, run=run_fail, client_factory=FakeClient) == {"agent-a": False}


def test_restart_flap_never_reports_a_down_check_as_up():
    state = new_state()
    state["checks"] = [tmux("agent-a")]
    FakeClient.answer = answer(tmux("agent-a"))
    reports = [watch_push.run_cycle(config(), state, run=run_fail, client_factory=FakeClient)
               for _ in range(3)]
    assert reports == [{}, {"agent-a": False}, {"agent-a": False}]


def test_debounce_with_settled_set_leaves_an_unsettled_first_failure_out():
    settled = set()
    assert watch_push.debounce({}, "n", False, 2, settled=settled) is None
    assert watch_push.debounce({"n": 1}, "n", False, 2, settled=settled) is False
    assert watch_push.debounce({}, "n", False, 2) is True


def test_names_leaving_the_list_drop_their_settled_mark():
    state = {"checks": [tmux("agent-a"), tmux("gone")], "fails": {"gone": 1}, "settled": {"gone", "agent-a"}}
    FakeClient.answer = answer(tmux("agent-a"))
    watch_push.run_cycle(config(), state, run=run_fail, client_factory=FakeClient)
    assert "gone" not in state["settled"]
    assert "agent-a" in state["settled"]


def test_load_config_refuses_a_checks_key(tmp_path):
    path = write_config(tmp_path, checks=[tmux("agent-a")])
    with pytest.raises(watch_push.ConfigError, match="checks now come from the service"):
        watch_push.load_config(path)


def test_dry_run_with_checks_prints_names_and_booleans_and_makes_no_client(tmp_path, monkeypatch, capsys):
    config_path = write_config(tmp_path)
    checks_path = write_json(tmp_path, "checks.json", [
        {"name": "up", "kind": "tmux_session", "session": "a"},
        {"name": "down", "kind": "tmux_session", "session": "b"},
    ])
    monkeypatch.setattr(watch_push, "Client", FakeClient)
    monkeypatch.setattr(watch_push.subprocess, "run",
                        lambda args, **k: done(0 if args[-1] == "a" else 1))
    assert watch_push.main(["--config", config_path, "--once", "--dry-run", "--checks", checks_path]) == 0
    assert capsys.readouterr().out == "up true\ndown false\n"
    assert FakeClient.instances == []


def test_dry_run_without_checks_exits_2(tmp_path, caplog):
    config_path = write_config(tmp_path)
    assert watch_push.main(["--config", config_path, "--once", "--dry-run"]) == 2
    assert "config error: --dry-run needs --checks FILE" in caplog.text


def test_checks_without_dry_run_exits_2(tmp_path, caplog):
    config_path = write_config(tmp_path)
    checks_path = write_json(tmp_path, "checks.json", [tmux("agent-a")])
    assert watch_push.main(["--config", config_path, "--once", "--checks", checks_path]) == 2
    assert "config error: --checks needs --dry-run" in caplog.text


@pytest.mark.parametrize("bad", [
    {"name": "a", "kind": "tmux_session", "session": "s"},
    [],
    [{"name": "bad name!", "kind": "tmux_session", "session": "s"}],
    [tmux("a"), tmux("a", "t")],
    [{"name": "a", "kind": "heartbeat_file", "path": "/x", "max_age": 5}],
    [{"name": "a", "kind": "process", "match": ""}],
    [{"name": "a", "kind": "heartbeat_file", "path": "~/x", "max_age": True}],
])
def test_bad_checks_file_exits_2(tmp_path, caplog, bad):
    config_path = write_config(tmp_path)
    checks_path = write_json(tmp_path, "checks.json", bad)
    assert watch_push.main(["--config", config_path, "--once", "--dry-run", "--checks", checks_path]) == 2
    err = caplog.text
    assert "config error:" in err
    assert "bad name!" not in err


def test_bad_config_exits_2(tmp_path, caplog):
    no_node = write_json(tmp_path, "nonode.json", {"url": "u"})
    assert watch_push.main(["--config", no_node, "--once"]) == 2
    with_checks = write_config(tmp_path, checks=[tmux("agent-a")])
    assert watch_push.main(["--config", with_checks, "--once"]) == 2
    assert "config error:" in caplog.text


def test_a_stop_signal_ends_the_pusher_cleanly_and_is_logged(tmp_path, monkeypatch, caplog):
    before = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(watch_push, "run_cycle", lambda config, state: None)
    try:
        assert watch_push.main(["--config", write_config(tmp_path), "--once"]) == 0
        handler = signal.getsignal(signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, before)
    assert handler is watch_push.stop
    with caplog.at_level(logging.INFO, logger="watch_push"), pytest.raises(SystemExit) as ended:
        handler(signal.SIGTERM, None)
    assert ended.value.code == 0
    assert "stop signal=%d" % signal.SIGTERM in caplog.text


def test_process_check_excludes_pusher_own_line_via_main_path(tmp_path, monkeypatch, capsys):
    config_path = write_config(tmp_path)
    checks_path = write_json(tmp_path, "checks.json", [
        {"name": "me", "kind": "process", "match": "watch_push"}])
    own = os.getpid()
    out = "%d python watch_push.py --config x\n" % own
    monkeypatch.setattr(watch_push.subprocess, "run", lambda a, **k: done(0, out))
    assert watch_push.main(["--config", config_path, "--once", "--dry-run", "--checks", checks_path]) == 0
    assert capsys.readouterr().out == "me false\n"


def test_push_exception_logs_type_only_and_loop_continues(caplog):
    caplog.set_level(logging.INFO)
    FakeClient.error = ValueError("secret detail must not appear")
    state = new_state()
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert len(FakeClient.instances) == 2
    text = caplog.text
    assert "ValueError" in text
    assert "secret detail" not in text


def test_log_line_carries_counts_and_never_a_name(caplog):
    caplog.set_level(logging.INFO)
    state = new_state()
    FakeClient.answer = answer(tmux("secretname", "secretsession"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    text = caplog.text
    assert "checks=1 true=1 false=0 pushed=True" in text
    assert "checks changed: now 1" in text
    assert "secretname" not in text
    assert "secretsession" not in text


@pytest.mark.parametrize("check", [
    {"name": "a", "kind": "tmux_session", "session": ""},
    {"name": "a", "kind": "process", "match": ""},
    {"name": "a", "kind": "heartbeat_file", "path": "", "max_age": 5},
    {"name": "a", "kind": "heartbeat_file", "path": "/x", "max_age": "5"},
    {"name": "a", "kind": "heartbeat_file", "path": "/x", "max_age": 0},
    {"name": "a", "kind": "heartbeat_file", "path": "/x", "max_age": True},
])
def test_unrunnable_returned_shapes_are_reported_false(check):
    state = new_state()
    FakeClient.answer = answer(check)
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    report = watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert report == {"a": False}


def test_runner_timeout_is_unread_and_runners_get_a_timeout():
    seen = []

    def hangs(args, **kw):
        seen.append(kw.get("timeout"))
        raise subprocess.TimeoutExpired(args, kw["timeout"])

    assert watch_push.tmux_session("agent-a", run=hangs) is None
    assert watch_push.process("agent-a", run=hangs) is None
    assert seen == [watch_push.RUN_TIMEOUT, watch_push.RUN_TIMEOUT]


def test_push_adds_the_config_url_host_to_no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.delenv("no_proxy", raising=False)
    watch_push.push("node-a", "https://watch.example.test/watchwire-mcp", {"a": True},
                    client_factory=FakeClient)
    assert os.environ["NO_PROXY"] == "localhost,watch.example.test"
    assert os.environ["no_proxy"] == "watch.example.test"


def test_a_test_leaves_no_proxy_value_behind_even_past_monkeypatch():
    # Drives the two hooks in conftest.py themselves, in the order pytest runs them around one test.
    import types

    import conftest
    saved = {key: os.environ.get(key) for key in conftest.PROXY_ENV}
    try:
        for start in ({}, {"NO_PROXY": "localhost"}):
            for key in conftest.PROXY_ENV:
                os.environ.pop(key, None)
            os.environ.update(start)
            item = types.SimpleNamespace(stash=pytest.Stash())
            next(conftest.pytest_runtest_setup(item))
            watch_push.push("node-a", "https://watch.example.test/watchwire-mcp", {"a": True},
                            client_factory=FakeClient)
            patch = pytest.MonkeyPatch()
            patch.setenv("NO_PROXY", "set-by-the-test")
            teardown = conftest.pytest_runtest_teardown(item)
            next(teardown)
            patch.undo()
            assert "watch.example.test" in os.environ["NO_PROXY"]
            with pytest.raises(StopIteration):
                next(teardown)
            assert {key: os.environ.get(key) for key in conftest.PROXY_ENV} == {
                "NO_PROXY": start.get("NO_PROXY"), "no_proxy": None}
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_push_does_not_duplicate_the_config_url_host_in_no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "watch.example.test")
    monkeypatch.setenv("no_proxy", "watch.example.test,localhost")
    watch_push.push("node-a", "https://watch.example.test/watchwire-mcp", {"a": True},
                    client_factory=FakeClient)
    assert os.environ["NO_PROXY"] == "watch.example.test"
    assert os.environ["no_proxy"] == "watch.example.test,localhost"


def test_push_with_a_url_that_has_no_host_adds_nothing_to_no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("no_proxy", "localhost")
    watch_push.push("node-a", "not-a-url", {"a": True}, client_factory=FakeClient)
    assert os.environ["NO_PROXY"] == "localhost"
    assert os.environ["no_proxy"] == "localhost"


def test_push_no_proxy_follows_the_url_not_a_fixed_host(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    watch_push.push("node-a", "https://other.example.test/x", {"a": True}, client_factory=FakeClient)
    assert os.environ["NO_PROXY"] == "other.example.test"
    assert not hasattr(watch_push, "PROXY_HOST")


def test_heartbeat_age_exactly_max_age_is_still_true(tmp_path):
    beat = tmp_path / "beat"
    beat.write_text("x")
    os.utime(beat, (1000, 1000))
    assert watch_push.heartbeat_file(str(beat), 300, now=lambda: 1300) is True
    assert watch_push.heartbeat_file(str(beat), 300, now=lambda: 1301) is False


def test_returned_list_is_capped_at_128_by_name_order():
    state = new_state()
    FakeClient.answer = answer(*[tmux("n%03d" % i) for i in range(140)])
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert [c["name"] for c in state["checks"]] == ["n%03d" % i for i in range(128)]


def test_returned_list_is_sorted_and_a_duplicate_name_keeps_the_first():
    state = new_state()
    first = {"name": "dup", "kind": "tmux_session", "session": "first"}
    second = {"name": "dup", "kind": "tmux_session", "session": "second"}
    FakeClient.answer = answer(tmux("zeta"), first, second, tmux("alpha"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert state["checks"] == [tmux("alpha"), first, tmux("zeta")]


def test_a_change_in_list_length_logs_one_counts_line(caplog):
    caplog.set_level(logging.INFO)
    state = new_state()
    FakeClient.answer = answer(tmux("a"), tmux("b"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert "checks changed: now 2" in caplog.text
    caplog.clear()
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert "checks changed" not in caplog.text


def log_check(path="~/app.log", regex="ERROR"):
    return {"name": "err", "kind": "log_match", "path": path, "regex": regex}


def drop_check(path="~/drop/*.json"):
    return {"name": "drop", "kind": "changed", "path": path}


def test_log_match_true_when_the_tail_matches(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "app.log").write_text("boot ok\nERROR disk\n")
    assert watch_push.run_check(log_check()) is True


def test_log_match_false_without_a_match_or_a_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "app.log").write_text("boot ok\n")
    assert watch_push.run_check(log_check()) is False
    assert watch_push.run_check(log_check(path="~/missing.log")) is False


def test_log_match_ignores_text_before_the_last_64_kib(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "app.log").write_text("ERROR early\n" + "x" * (watch_push.LOG_TAIL + 100))
    assert watch_push.run_check(log_check()) is False


def test_log_match_bad_regex_at_run_time_is_false(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "app.log").write_text("ERROR\n")
    assert watch_push.run_check(log_check(regex="(unclosed")) is False


def write_drop(tmp_path, name, mtime):
    path = tmp_path / "drop" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("{}")
    os.utime(path, (mtime, mtime))
    return path


def test_changed_first_run_is_true_and_same_state_stays_true(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    write_drop(tmp_path, "a.json", 1000)
    baselines = {}
    assert watch_push.run_check(drop_check(), baselines=baselines) is True
    assert watch_push.run_check(drop_check(), baselines=baselines) is True
    assert baselines == {"drop": {"path": "~/drop/*.json", "state": [1000, 1]}}


def test_changed_new_file_in_the_glob_is_false(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    write_drop(tmp_path, "a.json", 1000)
    baselines = {}
    watch_push.run_check(drop_check(), baselines=baselines)
    write_drop(tmp_path, "b.json", 1500)
    assert watch_push.run_check(drop_check(), baselines=baselines) is False


def test_changed_touched_file_is_false(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = write_drop(tmp_path, "a.json", 1000)
    baselines = {}
    watch_push.run_check(drop_check(), baselines=baselines)
    os.utime(path, (2000, 2000))
    assert watch_push.run_check(drop_check(), baselines=baselines) is False


def test_changed_path_change_takes_a_new_baseline(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    write_drop(tmp_path, "a.json", 1000)
    baselines = {}
    watch_push.run_check(drop_check(), baselines=baselines)
    assert watch_push.run_check(drop_check("~/drop/*.txt"), baselines=baselines) is True
    assert baselines["drop"]["path"] == "~/drop/*.txt"


def test_changed_without_baselines_is_true_for_dry_run(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    write_drop(tmp_path, "a.json", 1000)
    assert watch_push.run_check(drop_check()) is True


def test_a_name_dropped_from_the_list_loses_its_baseline():
    state = {"checks": [tmux("a"), tmux("gone")], "fails": {},
             "baselines": {"a": {"path": "~/x", "state": [1, 1]},
                           "gone": {"path": "~/y", "state": [1, 1]}}}
    FakeClient.answer = answer(tmux("a"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert state["baselines"] == {"a": {"path": "~/x", "state": [1, 1]}}


def test_run_cycle_keeps_a_changed_baseline_across_cycles(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    write_drop(tmp_path, "a.json", 1000)
    state = new_state()
    FakeClient.answer = answer(drop_check())
    watch_push.run_cycle(config(bad_checks=1), state, run=run_ok, client_factory=FakeClient)
    assert watch_push.run_cycle(config(bad_checks=1), state, run=run_ok, client_factory=FakeClient) == {"drop": True}
    write_drop(tmp_path, "b.json", 1500)
    assert watch_push.run_cycle(config(bad_checks=1), state, run=run_ok, client_factory=FakeClient) == {"drop": False}


def test_run_cycle_threads_now_to_heartbeat_checks(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    beat = tmp_path / "hb.json"
    beat.write_text("{}")
    os.utime(beat, (1000, 1000))
    state = {"checks": [{"name": "hb", "kind": "heartbeat_file", "path": "~/hb.json", "max_age": 300}],
             "fails": {}, "baselines": {}}
    FakeClient.answer = answer(state["checks"][0])
    report = watch_push.run_cycle(config(bad_checks=1), state, run=run_ok, now=lambda: 1100,
                                  client_factory=FakeClient)
    assert report == {"hb": True}


def test_run_cycle_threads_self_pid_to_process_checks():
    state = {"checks": [{"name": "p", "kind": "process", "match": "needle"}], "fails": {}, "baselines": {}}
    FakeClient.answer = answer(state["checks"][0])
    report = watch_push.run_cycle(config(bad_checks=1), state, run=lambda a, **k: done(0, "4242 needle\n"),
                                  self_pid=4242, client_factory=FakeClient)
    assert report == {"p": False}


def test_run_cycle_threads_run_to_tmux_checks():
    state = {"checks": [tmux("agent-a", "no-such-session-zz9")], "fails": {}, "baselines": {}}
    FakeClient.answer = answer(tmux("agent-a", "no-such-session-zz9"))
    report = watch_push.run_cycle(config(bad_checks=1), state, run=lambda a, **k: done(0),
                                  client_factory=FakeClient)
    assert report == {"agent-a": True}


def test_changed_new_file_with_an_older_mtime_is_false_by_count_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    write_drop(tmp_path, "a.json", 2000)
    baselines = {}
    assert watch_push.run_check(drop_check(), baselines=baselines) is True
    write_drop(tmp_path, "b.json", 1000)
    assert watch_push.run_check(drop_check(), baselines=baselines) is False


@pytest.mark.parametrize("pattern, text", [
    pytest.param("(a|a)*$", "a" * 40 + "!", id="exponential"),
    pytest.param(r"\d*\d*\d*\d*x", "1" * 2000, id="polynomial"),
])
def test_log_match_is_false_for_a_slow_pattern_within_the_bound(tmp_path, monkeypatch, pattern, text, short_regex_bound):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "app.log").write_text(text)
    started = time.monotonic()
    assert watch_push.run_check(log_check(regex=pattern)) is False
    assert time.monotonic() - started < short_regex_bound + 1.5


def write_config(tmp_path, **extra):
    path = tmp_path / "pusher.json"
    path.write_text(json.dumps({"node": "n", "url": "http://x", **extra}))
    return str(path)


def test_probe_is_true_on_exit_zero_and_false_on_nonzero():
    assert watch_push.probe(["/bin/true"], run=lambda argv, **kw: done(0)) is True
    assert watch_push.probe(["/bin/false"], run=lambda argv, **kw: done(1)) is False


def test_probe_is_unread_on_timeout_and_on_oserror():
    def timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 10)

    def missing(argv, **kw):
        raise OSError("no such file")

    assert watch_push.probe(["/bin/x"], run=timeout) is None
    assert watch_push.probe(["/bin/x"], run=missing) is None


@pytest.mark.parametrize("code,expected", [(0, True), (1, False), (2, None), (3, watch_push.HELD), (4, False),
                                           (127, False), (-9, False)])
def test_probe_reads_exit_two_alone_as_unread_and_exit_three_alone_as_held(code, expected):
    assert watch_push.probe(["/bin/x"], run=lambda argv, **kw: done(code)) is expected


def test_probe_logs_a_nonzero_exit_code_at_debug(caplog):
    with caplog.at_level(logging.DEBUG, logger="watch_push"):
        watch_push.probe(["/bin/x"], run=lambda argv, **kw: done(3))
        watch_push.probe(["/bin/x"], run=lambda argv, **kw: done(0))
    assert [record.getMessage() for record in caplog.records] == ["probe exit 3"]


def test_probe_check_missing_from_probes_is_false_and_runs_nothing():
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return done(0)

    check = {"name": "up", "kind": "probe", "probe": "absent"}
    assert watch_push.run_check(check, run=run, probes={"other": ["/bin/true"]}) is False
    assert watch_push.run_check(check, run=run) is False
    assert calls == []


def test_probe_check_runs_the_named_argv():
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return done(0)

    check = {"name": "up", "kind": "probe", "probe": "up"}
    assert watch_push.run_check(check, run=run, probes={"up": ["/bin/uptime", "900"]}) is True
    assert seen == [["/bin/uptime", "900"]]


def test_run_cycle_uses_the_config_probes():
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return done(0)

    config = {"node": "n", "url": "http://x", "interval": 60, "bad_checks": 2,
              "probes": {"up": ["/bin/uptime", "900"]}}
    state = {"checks": [{"name": "up", "kind": "probe", "probe": "up"}], "fails": {}, "baselines": {}}
    report = watch_push.run_cycle(config, state, run=run, client_factory=FakeClient)
    assert report == {"up": True}
    assert seen == [["/bin/uptime", "900"]]


def test_load_config_accepts_good_probes(tmp_path):
    config = watch_push.load_config(write_config(tmp_path, probes={"up": ["/usr/bin/uptime", "900"]}))
    assert config["probes"] == {"up": ["/usr/bin/uptime", "900"]}


@pytest.mark.parametrize("probes", [
    {"up": ["uptime", "900"]},
    {"up": []},
    {"up": ["/bin/x", 900]},
    {"up": ["/bin/x", ""]},
    {"bad name": ["/bin/x"]},
    {"up": ["/bin/x"] * 33},
    {"up": "/bin/x"},
    ["/bin/x"],
])
def test_load_config_refuses_bad_probes(tmp_path, probes):
    with pytest.raises(watch_push.ConfigError, match="probes must map names"):
        watch_push.load_config(write_config(tmp_path, probes=probes))


def test_load_config_absent_probes_is_empty(tmp_path):
    assert watch_push.load_config(write_config(tmp_path))["probes"] == {}


def test_probe_runner_gets_capture_and_timeout_and_no_shell():
    seen = {}

    def run(argv, **kw):
        seen["argv"] = argv
        seen["kwargs"] = kw
        return done(0)

    assert watch_push.probe(["/bin/true"], run=run) is True
    assert seen["argv"] == ["/bin/true"]
    assert seen["kwargs"] == {"capture_output": True, "timeout": watch_push.RUN_TIMEOUT}


def test_load_config_accepts_a_probe_with_32_elements(tmp_path):
    argv = ["/bin/x"] + ["a"] * 31
    config = watch_push.load_config(write_config(tmp_path, probes={"up": argv}))
    assert config["probes"] == {"up": argv}


def test_dry_run_main_prints_a_probe_true_from_the_config_probes(tmp_path, capsys):
    config = write_config(tmp_path, probes={"up": ["/usr/bin/true"]})
    checks = tmp_path / "checks.json"
    checks.write_text(json.dumps([{"name": "up", "kind": "probe", "probe": "up"}]))
    assert watch_push.main(["--config", config, "--once", "--dry-run", "--checks", str(checks)]) == 0
    assert capsys.readouterr().out.splitlines() == ["up true"]


def test_dry_run_probe_child_does_not_inherit_the_admin_token(tmp_path, capsys, monkeypatch):
    from watchwire_mcp import config as watchwire_config
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", "fake-admin-token-0123456789abcdef")
    config = write_config(tmp_path, probes={"clean": ["/bin/sh", "-c", 'test -z "$WATCHWIRE_ADMIN_TOKEN"']})
    checks = tmp_path / "checks.json"
    checks.write_text(json.dumps([{"name": "clean", "kind": "probe", "probe": "clean"}]))
    try:
        assert watch_push.main(["--config", config, "--once", "--dry-run", "--checks", str(checks)]) == 0
        assert capsys.readouterr().out.splitlines() == ["clean true"]
        assert "WATCHWIRE_ADMIN_TOKEN" not in os.environ
    finally:
        watchwire_config._secrets = None


def _secret_and_link(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    secret = tmp_path / ".claude" / "master.key"
    secret.write_text("0123456789")
    (tmp_path / "logs").mkdir()
    link = tmp_path / "logs" / "x.log"
    link.symlink_to(secret)
    return link


def test_log_match_never_reads_through_a_symlink_to_a_protected_file(tmp_path, monkeypatch, caplog):
    _secret_and_link(tmp_path, monkeypatch)
    with caplog.at_level("WARNING", logger="watch_push"):
        assert watch_push.log_match("~/logs/x.log", "^0") is False
    assert "protected location" in caplog.text
    assert "master.key" not in caplog.text


def test_symlinked_home_still_protects_its_secrets(tmp_path, monkeypatch, caplog):
    real_home = tmp_path / "data" / "x"
    real_home.mkdir(parents=True)
    linked_home = tmp_path / "home_x"
    linked_home.symlink_to(real_home)
    monkeypatch.setenv("HOME", str(linked_home))
    (real_home / ".claude").mkdir()
    (real_home / ".claude" / "master.key").write_text("0123456789")
    (real_home / "logs").mkdir()
    (real_home / "logs" / "x.log").symlink_to(linked_home / ".claude" / "master.key")
    with caplog.at_level("WARNING", logger="watch_push"):
        assert watch_push.log_match("~/logs/x.log", "^0") is False
    assert "protected location" in caplog.text


def test_heartbeat_never_reads_through_a_symlink_to_a_protected_file(tmp_path, monkeypatch):
    _secret_and_link(tmp_path, monkeypatch)
    assert watch_push.heartbeat_file("~/logs/x.log", 10 ** 9) is False


def test_changed_glob_skips_matches_that_resolve_to_a_protected_file(tmp_path, monkeypatch):
    _secret_and_link(tmp_path, monkeypatch)
    (tmp_path / "logs" / "plain.log").write_text("y")
    assert watch_push.glob_state("~/logs/*")[1] == 1


def _kb_store_topics(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    kb = tmp_path / ".claude" / "kb-store"
    (kb / "knowledge").mkdir(parents=True)
    (kb / "knowledge" / "t.md").write_text("GATE PASS x")
    (kb / "knowledge" / "x-tracker.md").write_text("GATE PASS x")
    (kb / ".git").mkdir()
    (kb / ".git" / "config").write_text("[remote]")
    (tmp_path / ".claude" / "secrets.vault").write_text("0123456789")
    (kb / "knowledge" / "s.md").symlink_to(tmp_path / ".claude" / "secrets.vault")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "x.log").symlink_to(kb / "knowledge" / "t.md")
    (kb / "knowledge" / "alias.md").symlink_to(kb / "knowledge" / "x-tracker.md")


def test_changed_glob_reads_one_topic_file_and_skips_tracker_and_vault_symlink(tmp_path, monkeypatch):
    _kb_store_topics(tmp_path, monkeypatch)
    assert watch_push.glob_state("~/.claude/kb-store/knowledge/t.md")[1] == 1
    assert watch_push.glob_state("~/.claude/kb-store/knowledge/x-tracker.md")[1] == 0
    assert watch_push.glob_state("~/.claude/kb-store/knowledge/s.md")[1] == 0


def test_changed_glob_skips_a_plain_named_symlink_to_a_tracker_topic(tmp_path, monkeypatch):
    _kb_store_topics(tmp_path, monkeypatch)
    checks.validate_check({"name": "a", "kind": "changed", "path": "~/.claude/kb-store/knowledge/alias.md"})
    assert watch_push.glob_state("~/.claude/kb-store/knowledge/alias.md")[1] == 0


def test_log_match_refuses_a_topic_file_and_a_symlink_to_it(tmp_path, monkeypatch, caplog):
    _kb_store_topics(tmp_path, monkeypatch)
    with caplog.at_level("WARNING", logger="watch_push"):
        assert watch_push.log_match("~/.claude/kb-store/knowledge/t.md", "x") is False
        assert watch_push.log_match("~/logs/x.log", "x") is False
    assert "protected location" in caplog.text


def test_heartbeat_refuses_a_symlink_to_a_topic_file(tmp_path, monkeypatch):
    _kb_store_topics(tmp_path, monkeypatch)
    assert watch_push.heartbeat_file("~/logs/x.log", 10 ** 9) is False


@pytest.mark.parametrize("pattern", ["~/.claude/kb-store/[.]git/config", "~/.claude/kb-store/?git/config"])
def test_kb_store_glob_class_never_reaches_the_hidden_git_dir(tmp_path, monkeypatch, pattern):
    _kb_store_topics(tmp_path, monkeypatch)
    assert checks.real_path_protected("~/.claude/kb-store/.git/config") is True
    assert watch_push.glob_state(pattern)[1] == 0


def test_glob_last_part_cannot_reach_a_key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "master.key").write_text("k")
    assert watch_push.glob_state("~/x/*.ke[y]")[1] == 0


def test_a_refused_check_is_logged_without_its_path(caplog):
    with caplog.at_level("WARNING", logger="watch_push"):
        watch_push.accept_checks([{"name": "bad", "kind": "log_match", "path": "~/.ssh/id_x", "regex": "a"}])
    assert "check refused" in caplog.text
    assert ".ssh" not in caplog.text


def test_run_cycle_reports_a_clean_log_match_false_on_the_first_cycle(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "app.log").write_text("all quiet\n")
    check = {"name": "errs", "kind": "log_match", "path": "~/app.log", "regex": "ERROR"}
    state = {"checks": [check], "fails": {}, "baselines": {}}
    FakeClient.answer = answer(check)
    assert watch_push.run_cycle(config(bad_checks=2), state, run=run_ok, client_factory=FakeClient) == {"errs": False}
    (tmp_path / "app.log").write_text("ERROR boom\n")
    assert watch_push.run_cycle(config(bad_checks=2), state, run=run_ok, client_factory=FakeClient) == {"errs": True}


# check cache and first-push retry

def test_load_config_check_cache_is_optional_and_must_be_a_path(tmp_path):
    base = {"node": "n", "url": "u"}
    assert watch_push.load_config(write_json(tmp_path, "a.json", base))["check_cache"] is None
    assert watch_push.load_config(write_json(tmp_path, "b.json", dict(base, check_cache="~/c.json")))["check_cache"] == "~/c.json"
    with pytest.raises(watch_push.ConfigError):
        watch_push.load_config(write_json(tmp_path, "c.json", dict(base, check_cache="")))


def test_a_successful_push_saves_the_list_and_a_restart_runs_it_first_cycle(tmp_path):
    cache = str(tmp_path / "state" / "checks.json")
    cfg = config(check_cache=cache, bad_checks=1)
    state = watch_push.new_state()
    FakeClient.answer = answer(tmux("a"), tmux("b"))
    assert watch_push.run_cycle(cfg, state, run=run_ok, client_factory=FakeClient) == {}
    cached = watch_push.load_cached_checks(cache)
    assert [c["name"] for c in cached] == ["a", "b"]
    restarted = watch_push.new_state(cached)
    assert watch_push.run_cycle(cfg, restarted, run=run_ok, client_factory=FakeClient) == {"a": True, "b": True}


def test_a_failed_push_writes_no_cache(tmp_path):
    cache = tmp_path / "checks.json"
    state = watch_push.new_state([tmux("a")])
    FakeClient.answer = None
    watch_push.run_cycle(config(check_cache=str(cache)), state, run=run_ok,
                         client_factory=lambda url: (_ for _ in ()).throw(OSError("down")))
    assert not cache.exists()
    assert state["pushed"] is False


def test_unreadable_or_bad_cache_starts_empty(tmp_path):
    assert watch_push.load_cached_checks(None) == []
    assert watch_push.load_cached_checks(str(tmp_path / "missing.json")) == []
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    assert watch_push.load_cached_checks(str(bad)) == []
    bad.write_text(json.dumps({"not": "a list"}))
    assert watch_push.load_cached_checks(str(bad)) == []


def test_next_delay_retries_fast_until_the_first_push_lands():
    state = watch_push.new_state()
    assert watch_push.next_delay(config(interval=60), state) == watch_push.RETRY_SECONDS
    assert watch_push.next_delay(config(interval=5), state) == 5
    state["pushed"] = True
    assert watch_push.next_delay(config(interval=60), state) == 60


def test_a_push_that_lands_marks_the_state_pushed(tmp_path):
    state = watch_push.new_state()
    FakeClient.answer = answer(tmux("a"))
    watch_push.run_cycle(config(), state, run=run_ok, client_factory=FakeClient)
    assert state["pushed"] is True


def test_checks_run_side_by_side_and_keep_their_own_results():
    together = threading.Barrier(watch_push.CHECK_WORKERS, timeout=30)

    def run(argv, **kwargs):
        together.wait()
        return subprocess.CompletedProcess(argv, 1 if argv[-1] == "n001" else 0, "", "")

    checks = [tmux("n%03d" % i, session="n%03d" % i) for i in range(watch_push.CHECK_WORKERS)]
    assert watch_push.run_checks(checks, run=run) == {
        check["name"]: check["name"] != "n001" for check in checks}


def test_a_config_error_reaches_the_real_stderr_of_the_program(tmp_path):
    """The program run as a process: its config error line reaches stderr in the log format, with exit 2."""
    config_path = write_config(tmp_path)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    run = subprocess.run([sys.executable, os.path.join(root, "pusher", "watch_push.py"), "--config", config_path,
                          "--once", "--dry-run"], capture_output=True, text=True, timeout=60,
                         env=log_checks.Env(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    assert run.returncode == 2, run.stderr
    assert "INFO watch_push pid=" in run.stderr and " start version=" in run.stderr, run.stderr
    assert "ERROR watch_push pid=" in run.stderr and "config error: --dry-run needs --checks FILE" in run.stderr, run.stderr


PUSHER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pusher", "watch_push.py")


def test_the_pusher_starts_with_no_mcp_package_installed(tmp_path):
    """No sdk field and no metadata read: a host with no mcp package still starts, runs the check and exits 0."""
    probe = subprocess.run([sys.executable, "-I", "-S", "-c",
                            "import importlib.metadata as m\n"
                            "try:\n    m.version('mcp')\nexcept m.PackageNotFoundError:\n    raise SystemExit(0)\n"
                            "raise SystemExit(1)"],
                           capture_output=True, text=True, timeout=60)
    assert probe.returncode == 0, "mcp must be absent in the isolated child: " + probe.stderr
    absent = "absent-" + uuid.uuid4().hex  # no process can carry this text: it is made here, at run time
    checks_path = write_json(tmp_path, "checks.json", [{"name": "proc", "kind": "process", "match": absent}])
    config_path = write_config(tmp_path)
    run = subprocess.run([sys.executable, "-I", "-S", PUSHER, "--config", config_path, "--dry-run",
                          "--checks", checks_path], capture_output=True, text=True, timeout=60,
                         env={"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"})
    assert run.returncode == 0, run.stderr
    start = [line for line in run.stderr.splitlines() if " start version=" in line]
    assert len(start) == 1, run.stderr
    assert start[0].endswith("start version=%s" % watch_push.VERSION), start[0]
    assert "sdk=" not in start[0], start[0]
    assert run.stdout.strip() == "proc false", run.stdout


def test_the_pusher_imports_only_the_standard_library_and_this_repo():
    """Every import in the pusher is stdlib or the repo's own watchwire_mcp package: no outside package."""
    with open(PUSHER, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            roots.add(node.module.split(".")[0])
    outside = sorted(roots - set(sys.stdlib_module_names) - {"watchwire_mcp"})
    assert outside == [], outside


# The unread state: a check whose state could not be read is neither up nor down.

def run_hangs(args, **kw):
    raise subprocess.TimeoutExpired(args, kw.get("timeout", 10))


def cycles(state, runs, **overrides):
    """One cycle per runner, with the service answering the same list each time; the report of each."""
    FakeClient.answer = answer(*state["checks"])
    return [watch_push.run_cycle(config(**overrides), state, run=run, client_factory=FakeClient) for run in runs]


def state_with(*checks):
    state = new_state()
    state["checks"] = list(checks)
    return state


PROC = {"name": "engine", "kind": "process", "match": "needle"}
PS_UP = lambda args, **kw: done(0, "4242 needle\n")
PS_GONE = lambda args, **kw: done(0, "4242 other\n")
PS_ERROR = lambda args, **kw: done(1, "")
PROBE = {"name": "up", "kind": "probe", "probe": "up"}
PROBES = {"up": ["/bin/x"]}


@pytest.mark.parametrize("unread", [run_hangs, PS_ERROR], ids=["ps-timeout", "ps-exit-1"])
def test_a_process_table_that_cannot_be_read_never_counts_toward_down(unread):
    state = state_with(PROC)
    reports = cycles(state, [PS_UP] + [unread] * 4)
    assert reports == [{"engine": True}] * 5
    assert state["fails"] == {"engine": 0} and state["unread"] == {"engine": 4}


def test_a_check_unread_for_unread_checks_cycles_is_reported_false_and_logged_once(caplog):
    state = state_with(PROC)
    with caplog.at_level(logging.WARNING, logger="watch_push"):
        reports = cycles(state, [PS_UP] + [run_hangs] * 7)
    assert reports == [{"engine": True}] * 5 + [{"engine": False}] * 3
    lines = [record.getMessage() for record in caplog.records if "unread" in record.getMessage()]
    assert lines == ["a check stayed unread 5 cycles in a row; reported false"]
    assert "engine" not in caplog.text


def test_unread_checks_comes_from_the_config():
    assert cycles(state_with(PROC), [PS_UP] + [run_hangs] * 2, unread_checks=2) == [
        {"engine": True}, {"engine": True}, {"engine": False}]


def test_a_name_never_seen_up_stays_out_of_the_report_while_unread():
    assert cycles(state_with(PROC), [run_hangs] * 5) == [{}] * 4 + [{"engine": False}]


def test_a_check_already_down_stays_down_while_unread():
    reports = cycles(state_with(PROC), [PS_UP, PS_GONE, PS_GONE, run_hangs, run_hangs])
    assert reports == [{"engine": True}, {"engine": True}] + [{"engine": False}] * 3


def test_a_read_ends_a_run_of_unread_cycles():
    state = state_with(PROC)
    reports = cycles(state, [PS_UP] + [run_hangs] * 4 + [PS_UP] + [run_hangs] * 4)
    assert reports == [{"engine": True}] * 10
    assert state["unread"] == {"engine": 4}


def test_an_unread_cycle_between_two_misses_neither_counts_nor_resets():
    reports = cycles(state_with(PROC), [PS_UP, PS_GONE, run_hangs, PS_GONE])
    assert reports == [{"engine": True}] * 3 + [{"engine": False}]


def test_a_tmux_that_does_not_answer_is_held_like_an_unread_process_table():
    def no_session(args, **kw):
        return done(1)

    reports = cycles(state_with(tmux("agent-a")), [run_ok, run_hangs, run_hangs, no_session, no_session])
    assert reports == [{"agent-a": True}] * 4 + [{"agent-a": False}]


def test_a_probe_that_exits_two_is_held_and_one_that_exits_one_is_down():
    def exits(code):
        return lambda argv, **kw: done(code)

    reports = cycles(state_with(PROBE), [exits(0), exits(2), exits(2), exits(2), exits(1), exits(1)],
                     probes=PROBES)
    assert reports == [{"up": True}] * 5 + [{"up": False}]


def exits(*codes):
    """One runner per exit code, for a probe check."""
    return [lambda argv, code=code, **kw: done(code) for code in codes]


def test_a_probe_that_exits_three_keeps_its_last_verdict_however_long_it_lasts():
    state = state_with(PROBE)
    assert cycles(state, exits(0, *[3] * 9), probes=PROBES) == [{"up": True}] * 10
    assert state["unread"] == {} and state["fails"] == {"up": 0}
    assert cycles(state_with(PROBE), exits(0, 1, 1, *[3] * 7), probes=PROBES) == (
        [{"up": True}] * 2 + [{"up": False}] * 8)
    assert cycles(state_with(PROBE), exits(*[3] * 7), probes=PROBES) == [{}] * 7


def test_a_held_cycle_neither_adds_to_the_unread_count_nor_clears_it():
    state = state_with(PROBE)
    reports = cycles(state, exits(0, 2, 2, 3, 2, 2, 2), probes=PROBES)
    assert reports == [{"up": True}] * 6 + [{"up": False}]
    assert state["unread"] == {"up": 5}


def test_a_check_reported_false_as_unread_stays_false_while_held():
    reports = cycles(state_with(PROBE), exits(0, *[2] * 5, 3, 3), probes=PROBES)
    assert reports == [{"up": True}] * 5 + [{"up": False}] * 3


def test_a_check_down_as_unread_stays_down_on_a_read_that_misses():
    down = [{"up": True}] * 5 + [{"up": False}]
    state = state_with(PROBE)
    assert cycles(state, exits(0, *[2] * 5), probes=PROBES) == down
    assert state["fails"] == {"up": config()["bad_checks"]}
    assert cycles(state, exits(1, 1), probes=PROBES) == [{"up": False}] * 2
    assert cycles(state_with(PROBE), exits(0, *[2] * 5, 3, 1), probes=PROBES) == down + [{"up": False}] * 2
    assert cycles(state_with(PROBE), exits(*[2] * 5, 1), probes=PROBES) == [{}] * 4 + [{"up": False}] * 2


def test_a_check_down_as_unread_comes_back_only_on_a_read_that_passes():
    reports = cycles(state_with(PROBE), exits(0, *[2] * 5, 0, 1, 1), probes=PROBES)
    assert reports == [{"up": True}] * 5 + [{"up": False}, {"up": True}, {"up": True}, {"up": False}]


def test_a_tmux_ended_by_a_signal_is_unread():
    killed = lambda args, **kw: done(-9)  # noqa: E731
    assert watch_push.tmux_session("agent-a", run=killed) is None
    assert cycles(state_with(tmux("agent-a")), [run_ok, killed, killed, killed]) == [{"agent-a": True}] * 4


def test_a_held_cycle_between_two_misses_neither_counts_nor_resets():
    assert cycles(state_with(PROBE), exits(0, 1, 3, 1), probes=PROBES) == [{"up": True}] * 3 + [{"up": False}]


def test_dry_run_prints_held_for_a_probe_that_asked_to_be_held(capsys):
    watch_push.dry_run([PROBE], run=exits(3)[0], probes=PROBES)
    assert capsys.readouterr().out == "up held\n"
    assert (watch_push.PROBE_UNREAD, watch_push.PROBE_HELD) == (2, 3)


def test_a_name_leaving_the_list_drops_its_unread_count():
    state = state_with(PROC, tmux("gone"))
    state["unread"] = {"gone": 3, "engine": 1}
    FakeClient.answer = answer(PROC)
    watch_push.run_cycle(config(), state, run=run_hangs, client_factory=FakeClient)
    assert state["unread"] == {"engine": 2}


def test_a_json_check_is_never_held_as_unread(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    check = {"name": "v", "kind": "json_value", "path": "~/missing.json", "select": "a", "op": "present"}
    assert cycles(state_with(check), [run_hangs] * 6) == [{"v": False}] * 6


@pytest.mark.parametrize("key", ["interval", "bad_checks", "unread_checks"])
@pytest.mark.parametrize("value", [0, -1, True, "5", 1.5, None])
def test_load_config_refuses_a_count_that_is_not_a_positive_integer(tmp_path, key, value):
    with pytest.raises(watch_push.ConfigError, match="%s must be a positive integer" % key):
        watch_push.load_config(write_config(tmp_path, **{key: value}))


def test_load_config_unread_checks_defaults_to_five_and_takes_a_number(tmp_path):
    assert watch_push.load_config(write_config(tmp_path))["unread_checks"] == 5 == watch_push.UNREAD_CHECKS
    assert watch_push.load_config(write_config(tmp_path, unread_checks=9))["unread_checks"] == 9


def test_dry_run_prints_unread_for_a_check_that_could_not_be_read(capsys):
    watch_push.dry_run([PROC, tmux("agent-a")], run=run_hangs)
    assert capsys.readouterr().out == "engine unread\nagent-a unread\n"


# A named pipe is never opened: a plain open of one waits for a writer.

def within(seconds, call):
    """The call's result, or the string "blocked" when it has not returned in time."""
    box = []

    def work():
        try:
            box.append((call(), None))
        except Exception as exc:  # handed back to the test's own thread below
            box.append((None, exc))

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(seconds)
    if not box:
        return "blocked"
    if box[0][1] is not None:
        raise box[0][1]
    return box[0][0]


@pytest.mark.parametrize("check", [
    {"name": "v", "kind": "json_value", "path": "~/pipes/p", "select": "a", "op": "absent"},
    {"name": "l", "kind": "log_match", "path": "~/pipes/p", "regex": "x"},
    {"name": "j", "kind": "json_above", "path": "~/pipes/*", "key": "seconds", "value": 1},
], ids=["json_value", "log_match", "json_above"])
def test_a_named_pipe_is_refused_at_once_and_reads_false(tmp_path, monkeypatch, check):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "pipes").mkdir()
    os.mkfifo(str(tmp_path / "pipes" / "p"))
    assert within(5, lambda: watch_push.run_check(check)) is False


def test_open_regular_reads_a_file_and_refuses_a_folder_and_a_pipe(tmp_path):
    (tmp_path / "f").write_bytes(b"abc")
    with watch_push.open_regular(str(tmp_path / "f")) as fh:
        assert fh.read() == b"abc"
    with pytest.raises(OSError):
        watch_push.open_regular(str(tmp_path))
    os.mkfifo(str(tmp_path / "p"))
    with pytest.raises(OSError, match="not a regular file"):
        within(5, lambda: watch_push.open_regular(str(tmp_path / "p")))


def test_open_regular_refuses_a_device():
    with pytest.raises(OSError, match="not a regular file"):
        watch_push.open_regular(os.devnull)


def test_open_regular_closes_what_it_refuses(monkeypatch):
    closed, close = [], os.close
    monkeypatch.setattr(watch_push.os, "close", lambda fd: (closed.append(fd), close(fd)))
    with pytest.raises(OSError, match="not a regular file"):
        watch_push.open_regular(os.devnull)
    monkeypatch.undo()
    assert len(closed) == 1
    with pytest.raises(OSError):
        os.fstat(closed[0])


def test_a_refused_check_is_logged_without_its_name(caplog):
    with caplog.at_level("WARNING", logger="watch_push"):
        watch_push.accept_checks([{"name": "made-up-project", "kind": "log_match", "path": "~/.ssh/id_x", "regex": "a"},
                                  {"name": "other-thing", "kind": "process"}, "not-a-check"])
    assert [record.getMessage() for record in caplog.records] == [
        "check refused, reported false: path",
        "check refused, reported false: missing_key",
        "check refused, reported false: shape"]


def open_folder(tmp_path, monkeypatch, home="home"):
    """A cache folder an older pusher left open to other users, with a home folder beside it."""
    (tmp_path / "home").mkdir()
    (tmp_path / "home").chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / home))
    folder = tmp_path / "cache"
    folder.mkdir()
    folder.chmod(0o755)
    return folder


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_a_cache_folder_that_is_already_there_is_closed_to_other_users(tmp_path, monkeypatch):
    folder = open_folder(tmp_path, monkeypatch)
    watch_push.save_checks(str(folder / "checks.json"), [])
    assert mode_of(folder) == 0o700 and (folder / "checks.json").exists()


def test_the_home_folder_keeps_its_mode_when_the_cache_is_kept_in_it(tmp_path, monkeypatch):
    open_folder(tmp_path, monkeypatch)
    watch_push.save_checks("~/checks.json", [])
    assert mode_of(tmp_path / "home") == 0o755 and (tmp_path / "home" / "checks.json").exists()


def test_a_cache_folder_the_pusher_makes_is_never_open_even_for_a_moment(tmp_path, monkeypatch):
    monkeypatch.setattr(watch_push.os, "chmod", lambda path, mode: None)
    cache = tmp_path / "made" / "checks.json"
    watch_push.save_checks(str(cache), [])
    assert mode_of(cache.parent) == 0o700 and cache.exists()


def test_a_cache_folder_of_another_user_keeps_its_mode(tmp_path, monkeypatch):
    folder = open_folder(tmp_path, monkeypatch)
    uid = os.getuid()
    monkeypatch.setattr(watch_push.os, "getuid", lambda: uid + 1)
    watch_push.save_checks(str(folder / "checks.json"), [])
    assert mode_of(folder) == 0o755 and (folder / "checks.json").exists()


def test_a_cache_folder_is_closed_when_there_is_no_home_folder(tmp_path, monkeypatch):
    folder = open_folder(tmp_path, monkeypatch, home="no-such-home")
    watch_push.save_checks(str(folder / "checks.json"), [])
    assert mode_of(folder) == 0o700 and (folder / "checks.json").exists()


def test_the_check_cache_folder_is_made_private(tmp_path):
    cache = tmp_path / "state" / "checks.json"
    watch_push.save_checks(str(cache), [])
    assert stat.S_IMODE(cache.parent.stat().st_mode) == 0o700


BAD_CHECKS = [{"name": "nul", "kind": "tmux_session", "session": "a\x00"},
              {"name": "lone", "kind": "process", "match": "\udc80"},
              {"name": "huge", "kind": "json_above", "path": "~/a", "key": "k", "value": 10 ** 400}]


@pytest.mark.parametrize("item", BAD_CHECKS)
def test_a_check_with_a_bad_character_or_number_is_refused_the_normal_way(tmp_path, item):
    assert watch_push.accept_checks([item]) == ([{"name": item["name"]}], 0)
    path = tmp_path / "checks.json"
    path.write_text(json.dumps([item]))
    assert watch_push.load_cached_checks(str(path)) == [{"name": item["name"]}]
    with pytest.raises(watch_push.ConfigError):
        watch_push.load_checks_file(str(path))


@pytest.mark.parametrize("error", [RuntimeError("x"), OverflowError("x"), OSError(22, "x"), RecursionError("x")])
def test_a_check_the_validator_raises_on_is_refused_and_the_rest_are_judged(monkeypatch, caplog, error):
    real = watch_push.validate_check

    def validate(item):
        if item["name"] == "a-bad":
            raise error
        real(item)

    monkeypatch.setattr(watch_push, "validate_check", validate)
    with caplog.at_level("WARNING", logger="watch_push"):
        got = watch_push.accept_checks([tmux("a-bad"), tmux("good")])
    assert got == ([{"name": "a-bad"}, tmux("good")], 0)
    assert [r.getMessage() for r in caplog.records] == ["check refused, reported false: error"]


def raising_run(error):
    def run(argv, **kwargs):
        if "boom" in argv:
            raise error
        return done(0)
    return run


@pytest.mark.parametrize("error", [ValueError("embedded null byte"), OSError(22, "x"), OverflowError("x"),
                                   RuntimeError("SECRET")])
def test_a_check_that_raises_reads_false_and_the_others_still_run_and_push(monkeypatch, caplog, error):
    real = watch_push.run_check

    def run_one(check, **kwargs):
        if check["name"] == "bad":
            raise error
        return real(check, **kwargs)

    monkeypatch.setattr(watch_push, "run_check", run_one)
    checks_now = [tmux("bad"), tmux("good")]
    state = {"checks": checks_now, "fails": {}}
    FakeClient.answer = answer(*checks_now)
    with caplog.at_level("WARNING", logger="watch_push"):
        report = watch_push.run_cycle(config(bad_checks=3), state, run=raising_run(error),
                                      client_factory=FakeClient)
    assert report == {"bad": False, "good": True}
    assert FakeClient.instances[0].calls[0][1]["report"] == report
    assert [r.getMessage() for r in caplog.records] == [
        "check raised %s; reported false" % type(error).__name__]


def test_a_check_that_raised_stays_down_until_a_read_passes(monkeypatch):
    outcomes = [ValueError("x"), None, True]

    def run_one(check, **kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(watch_push, "run_check", run_one)
    state = {"checks": [tmux("a")], "fails": {}, "settled": {"a"}}
    FakeClient.answer = answer(tmux("a"))
    got = [watch_push.run_cycle(config(), state, client_factory=FakeClient) for _ in range(3)]
    assert got == [{"a": False}, {"a": False}, {"a": True}]


def test_the_dry_run_prints_false_for_a_check_that_raises(monkeypatch, capsys):
    real = watch_push.run_check

    def run_one(check, **kwargs):
        if check["name"] == "bad":
            raise ValueError("x")
        return real(check, **kwargs)

    monkeypatch.setattr(watch_push, "run_check", run_one)
    watch_push.dry_run([tmux("bad"), tmux("good")], run=lambda argv, **kw: done(0))
    assert capsys.readouterr().out == "bad false\ngood true\n"


@pytest.mark.parametrize("stopper", [KeyboardInterrupt, SystemExit])
def test_a_stop_raised_inside_a_check_is_not_caught(monkeypatch, stopper):
    def run_one(check, **kwargs):
        raise stopper()

    def validate(item):
        raise stopper()

    monkeypatch.setattr(watch_push, "run_check", run_one)
    with pytest.raises(stopper):
        watch_push.run_checks([tmux("a")])
    monkeypatch.setattr(watch_push, "validate_check", validate)
    with pytest.raises(stopper):
        watch_push.accept_checks([tmux("a")])


@pytest.mark.parametrize("item,code,absent", [
    ({"name": "a", "kind": "x\n2026-01-01 WARNING forged"}, "kind", "forged"),
    ({"name": "a", "kind": "process", "match": "m", "secret-name": 1}, "unknown_key", "secret-name"),
    ({"name": "a", "kind": "bad-kind"}, "kind", "bad-kind"),
])
def test_the_refusal_line_holds_nothing_the_service_sent(caplog, item, code, absent):
    with caplog.at_level("WARNING", logger="watch_push"):
        watch_push.accept_checks([item])
    message, = [r.getMessage() for r in caplog.records]
    assert message == "check refused, reported false: %s" % code
    assert "\n" not in message and absent not in message


@pytest.mark.parametrize("linked", ["tmp", "cache"])
def test_the_check_cache_is_written_without_following_a_link(tmp_path, linked):
    victim, cache = tmp_path / "victim.txt", tmp_path / "state" / "checks.json"
    victim.write_text("keep")
    cache.parent.mkdir()
    os.symlink(victim, str(cache) + ".tmp" if linked == "tmp" else str(cache))
    watch_push.save_checks(str(cache), [tmux("a")])
    assert victim.read_text() == "keep"
    assert json.loads(cache.read_text()) == [tmux("a")] and not cache.is_symlink()


def test_the_check_cache_is_a_mode_600_file_with_no_temporary_left(tmp_path):
    cache = tmp_path / "state" / "checks.json"
    watch_push.save_checks(str(cache), [tmux("a")])
    assert mode_of(cache) == 0o600 and os.listdir(cache.parent) == ["checks.json"]


@pytest.mark.parametrize("failing", ["mkstemp", "replace"])
def test_a_failed_cache_write_is_one_warning_and_leaves_no_temporary(tmp_path, monkeypatch, caplog, failing):
    def fail(*args, **kwargs):
        raise PermissionError("no")

    target = watch_push.tempfile if failing == "mkstemp" else watch_push.os
    monkeypatch.setattr(target, failing, fail)
    with caplog.at_level("WARNING", logger="watch_push"):
        watch_push.save_checks(str(tmp_path / "state" / "checks.json"), [])
    assert [r.getMessage() for r in caplog.records] == ["check cache write failed: PermissionError"]
    assert os.listdir(tmp_path / "state") == []


@pytest.mark.parametrize("before,after", [(0o2775, 0o2700), (0o1777, 0o1700), (0o755, 0o700)])
def test_closing_a_cache_folder_keeps_its_special_bits(tmp_path, monkeypatch, before, after):
    folder = open_folder(tmp_path, monkeypatch)
    os.chown(folder, -1, os.getgid())
    folder.chmod(before)
    assert mode_of(folder) == before
    watch_push.save_checks(str(folder / "checks.json"), [])
    assert mode_of(folder) == after


@pytest.mark.parametrize("path", ["checks.json", "./checks.json"])
def test_a_cache_path_with_no_folder_leaves_the_current_folder_alone(tmp_path, monkeypatch, path):
    folder = open_folder(tmp_path, monkeypatch)
    monkeypatch.chdir(folder)
    watch_push.save_checks(path, [])
    assert mode_of(folder) == 0o755 and mode_of(folder / "checks.json") == 0o600


def log_of(tmp_path, size):
    path = tmp_path / "push.log"
    with open(path, "a") as fh:
        fh.truncate(size)
    return os.open(path, os.O_RDWR)


def test_a_log_nobody_rotates_is_one_warning_each_time_it_grows_past_the_limit(tmp_path, caplog):
    fd, state, limit = log_of(tmp_path, 0), {}, watch_push.LOG_OVER
    said = f"log not rotated: this log is {limit} bytes, check the watchwire-push-rotate job"
    try:
        for size, lines in ((limit - 1, 0), (limit, 1), (limit, 1), (0, 1), (limit, 2)):
            os.ftruncate(fd, size)
            watch_push.warn_unrotated_log(state, fd)
            assert [(r.levelname, r.getMessage()) for r in caplog.records] == [("WARNING", said)] * lines
    finally:
        os.close(fd)


def test_a_log_that_is_not_a_file_is_never_called_unrotated(monkeypatch, caplog):
    monkeypatch.setattr(watch_push, "LOG_OVER", 0)
    read, write = os.pipe()
    try:
        watch_push.warn_unrotated_log({}, write)
    finally:
        os.close(read)
        os.close(write)
    assert caplog.records == []


def test_the_pusher_reads_the_size_of_its_own_log(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps(
        {"node": "node-a", "url": "http://127.0.0.1:9/mcp", "interval": 60, "bad_checks": 2}))
    fd = log_of(tmp_path, watch_push.LOG_OVER)
    try:
        os.lseek(fd, 0, os.SEEK_END)
        subprocess.run([sys.executable, os.path.join(APP, "pusher", "watch_push.py"), "--config",
                        str(tmp_path / "config.json"), "--once"], stderr=fd, timeout=60,
                       env=log_checks.Env(os.environ, WATCHWIRE_ADMIN_TOKEN="x" * 40), check=False)
        os.lseek(fd, watch_push.LOG_OVER, os.SEEK_SET)
        assert b"log not rotated: this log is " in os.read(fd, 65536)
    finally:
        os.close(fd)


# What the push says about a false that no read stands behind.

def sent_unread():
    """The unread names of each push so far, None where the push named none."""
    return [client.calls[0][1].get("unread") for client in FakeClient.instances]


def test_the_push_names_a_check_unread_from_the_cycle_it_reads_false():
    cycles(state_with(PROC), [run_hangs] * 6 + [PS_UP])
    assert sent_unread() == [None] * 4 + [["engine"]] * 2 + [None]


def test_a_read_that_misses_after_unread_cycles_is_a_real_false():
    reports = cycles(state_with(PROC), [run_hangs] * 5 + [PS_GONE])
    assert reports[-1] == {"engine": False}
    assert sent_unread()[-2:] == [["engine"], None]


def test_a_check_found_down_is_not_named_unread_for_a_few_unread_cycles():
    reports = cycles(state_with(PROC), [PS_GONE, PS_GONE] + [run_hangs] * 4)
    assert reports[-1] == {"engine": False}
    assert sent_unread() == [None] * 6


def test_the_push_names_a_check_that_raised_until_a_read_ends_it(monkeypatch):
    outcomes = [ValueError("x"), None, watch_push.HELD, False]

    def run_one(check, **kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(watch_push, "run_check", run_one)
    assert cycles(state_with(PROC), [None] * 4) == [{"engine": False}] * 4
    assert sent_unread() == [["engine"]] * 3 + [None]


def test_the_push_names_a_check_this_pusher_cannot_run():
    cycles(state_with({"name": "newer"}, PROC), [PS_UP])
    assert sent_unread() == [["newer"]]
