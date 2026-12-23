"""The map in docs/teardown shows the service's own timings and wake lines, and loads nothing else."""

import inspect
import json
import os
import re

import pytest

from pusher import watch_push
from watchwire_mcp import digest, engine, poller
from watchwire_mcp.adapters import azure, github, http_probe, jira, kb, process

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def page():
    with open(os.path.join(APP_DIR, "docs", "teardown", "index.html"), encoding="utf-8") as fh:
        return fh.read()


def report(node, kind, up=(), down=(), stale=False):
    return {"ref": node, "limit": 300, "stale": stale, "up": list(up), "down": list(down),
            "kinds": {name: kind for name in (*up, *down)}, "limits": {}}


def fell(node, name):
    return process.diff(report(node, "tmux_session", up=[name]), report(node, "tmux_session", down=[name]))


TICKET = {"key": "OPS-318", "comments": {}, "status": "In Progress", "assignee": "Alex Example"}
STORAGE = {"ref": "storage", "failing": False, "ready": True, "pred": "above 80", "value": 84}
SHOP = {"ref": "https://status.example.com/shop", "reachable": True, "pred": "gt 500", "value": "640"}
NOTE = {"topic": "login-outage-cause", "exists": False, "digest": None, "heading": ""}

LINES = [
    ("ops-318", "jira", jira.diff(TICKET, {**TICKET, "comments": {"1": "Alex Example at 14:02:41"}, "status": "Ready to Test"})),
    ("storage-limit", "azure", azure.diff({**STORAGE, "holds": False}, {**STORAGE, "holds": True})),
    ("shop-queue", "http_probe", http_probe.diff({**SHOP, "holds": False}, {**SHOP, "holds": True})),
    ("outage-note", "kb", kb.diff(NOTE, {**NOTE, "exists": True, "digest": "x",
                                         "heading": "Login outage: the cause"})),
    ("nightly-jobs", "process", fell("batch-1", "backup")),
    ("laptop-sessions", "process", fell("laptop-1", "builder")),
    ("agent-pool", "process", fell("agents-1", "release")),
    ("db-errors", "process", process.diff(report("db-1", "log_match", down=["disk-full"]),
                                          report("db-1", "log_match", up=["disk-full"]))),
    ("nas-watch", "process", process.diff(report("nas-1", "probe"), report("nas-1", "probe", stale=True))),
]


@pytest.mark.parametrize("wid, source, events", LINES, ids=[wid for wid, _, _ in LINES])
def test_each_follow_shows_the_line_its_source_makes(wid, source, events):
    assert events
    for event in events:
        assert "NEW %s src=%s :: %s" % (wid, source, event) in page()


def test_the_merge_shows_the_real_closing_line():
    def answers(state, merged):
        def call(path, _args):
            if "/check-runs" in path:
                return {"check_runs": []}
            if "/pulls/42?" in path:
                return {"head": {"sha": "4f1c2ab"}, "state": state, "merged": merged}
            return []
        return call
    target = {"repo": "example/shop", "pr": 42}
    watch = {"source": "github", "target": target, "cursor": github.snapshot(answers("open", False), target)}
    lines, _ = engine.poll_watches({"pr-42": watch}, lambda _: answers("closed", True), 100, {})
    assert len(lines) == 1 and lines[0] in page()


def test_every_wake_opens_with_the_real_head():
    assert "const HEAD='%s\\n';" % digest.HEAD in page()


def test_the_page_timings_are_the_code_s(tmp_path):
    config = tmp_path / "pusher.json"
    config.write_text(json.dumps({"node": "laptop-1", "url": "https://example.com/mcp"}))
    pusher = watch_push.load_config(str(config))
    tick = inspect.signature(poller.Poller.run).parameters["tick"].default
    look, down = github.MIN_POLL + tick, pusher["interval"] * pusher["bad_checks"]
    text = page()
    assert "every %d s" % tick in text
    assert "a round waits %d s at most" % poller.ROUND_SECONDS in text
    assert poller.CHAT_READERS == poller.RECORD_READERS == 4 and text.count("'4 reads at once'") == 2
    for seconds in (look, down, down + look, pusher["interval"] + look, 300 + look):
        assert "'%d s at most'" % seconds in text


def test_the_page_loads_nothing():
    assert not re.search(r"""<(?:script|link|img|iframe)[^>]*\s(?:src|href)=|@import|url\(|fetch\(|import\(""", page())
