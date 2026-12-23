"""The json_above check: a number in the newest usable JSON file, from validation to the wake line."""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pusher"))
import watch_push
from watchwire_mcp import checks as c
from watchwire_mcp.adapters import process

SUITE = "~/.claude/test-timings/app/run-*.jsonl"
CHECK = {"name": "slow-app", "kind": "json_above", "path": SUITE, "key": "seconds", "value": 60,
         "where": {"exitstatus": 0}}


@pytest.fixture
def runs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = tmp_path / ".claude" / "test-timings" / "app"
    folder.mkdir(parents=True)
    count = [0]

    def add(*records, text=None):
        count[0] += 1
        path = folder / ("run-%03d.jsonl" % count[0])
        path.write_text(text if text is not None else "".join(json.dumps(r) + "\n" for r in records))
        os.utime(path, (count[0], count[0]))
        return path
    return add


def finish(seconds, status=0):
    return {"event": "session_finish", "seconds": seconds, "exitstatus": status}


def test_the_newest_finished_run_decides(runs):
    assert watch_push.run_check(CHECK) is False
    runs({"event": "test"}, finish(90))
    assert watch_push.run_check(CHECK) is True
    runs(finish(60))
    assert watch_push.run_check(CHECK) is False


@pytest.mark.parametrize("later", [
    '{"event": "test", "id": "x"}\n', "", '{"seconds": 5, "exitst', "[1]\n", '{"seconds": true, "exitstatus": 0}\n',
    '{"seconds": 5, "exitstatus": 1}\n', '{"seconds": 5, "exitstatus": false}\n', '{"seconds": 5}\n'])
def test_an_unusable_newer_file_is_passed_over(runs, later):
    runs(finish(90))
    runs(text=later)
    assert watch_push.run_check(CHECK) is True


def test_only_the_newest_files_are_read(runs):
    runs(finish(90))
    for _ in range(watch_push.JSON_FILES):
        runs({"event": "test"})
    assert watch_push.run_check(CHECK) is False


def test_a_symlink_to_a_protected_file_is_never_read(runs, tmp_path):
    secret = tmp_path / ".ssh" / "x.jsonl"
    secret.parent.mkdir()
    secret.write_text(json.dumps(finish(90)))
    link = tmp_path / ".claude" / "test-timings" / "app" / "run-999.jsonl"
    link.symlink_to(secret)
    assert watch_push.run_check(CHECK) is False


@pytest.mark.parametrize("path", [
    "~/.claude/test-timings/*/run-*.jsonl", "~/.claude/test-timings/app/*", "~/.claude/test-timings/app/x/run-1.jsonl",
    "~/.claude/other/app/run-1.jsonl", "~/.claude/test-timings/.x/run-1.jsonl", "~/.ssh/run-1.jsonl"])
def test_other_protected_paths_stay_refused(path):
    with pytest.raises(ValueError, match="path reads a protected location"):
        c.validate_check(dict(CHECK, path=path))


@pytest.mark.parametrize("kind,extra", [("changed", {}), ("log_match", {"regex": "x"}), ("heartbeat_file", {"max_age": 5})])
def test_the_timings_exception_is_for_json_above_only(kind, extra):
    with pytest.raises(ValueError, match="path reads a protected location"):
        c.validate_check(dict({"name": "n", "kind": kind, "path": SUITE}, **extra))


@pytest.mark.parametrize("change,text", [
    ({"value": "60"}, "value must be a number"), ({"value": True}, "value must be a number"),
    ({"value": float("nan")}, "value must be a number"), ({"key": "a b"}, "key must be 1 to 64"),
    ({"where": {}}, "where must be an object"), ({"where": {"a": [1]}}, "where must be an object"),
    ({"where": {str(n): n for n in range(6)}}, "where must be an object"),
    ({"path": "~/a/**/x.jsonl"}, "may not use"), ({"other": 1}, "unknown key: other")])
def test_bad_fields_are_refused(change, text):
    with pytest.raises(ValueError, match=text):
        c.validate_check(dict(CHECK, **change))


def test_where_is_optional_and_only_for_json_above():
    c.validate_check(CHECK)
    c.validate_check({k: v for k, v in CHECK.items() if k != "where"})
    with pytest.raises(ValueError, match="unknown key: where"):
        c.validate_check({"name": "n", "kind": "process", "match": "x", "where": {"a": 1}})


def test_the_wake_names_the_limit_and_only_the_rise_wakes():
    target = {"node": "n", "checks": [CHECK]}
    low, high = (process.snapshot(lambda tool, args, up=up: {"age": 1, "report": {"slow-app": up}}, target)
                 for up in (False, True))
    assert process.diff(low, high) == ["Check slow-app: seconds above 60 on n"]
    assert process.diff(high, low) == []


def test_it_is_reported_as_read_with_no_debounce(runs):
    class Client:
        def __init__(self, url):
            pass

        def call(self, tool, args):
            return {"checks": [CHECK]}
    runs(finish(5))
    state = watch_push.new_state([CHECK])
    config = {"node": "n", "url": "https://h.example/x", "bad_checks": 2, "probes": {}, "check_cache": None}
    assert watch_push.run_cycle(config, state, client_factory=Client) == {"slow-app": False}
