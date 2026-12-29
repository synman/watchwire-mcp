"""The mcp adapter: allowed servers, the read-only gate before every call, select, predicates,
background runs and failure safety."""

import logging
import re
import urllib.error

import pytest

from watchwire_mcp import availability, engine
from watchwire_mcp.adapters import mcp

SERVER = "metrics-mcp"
FEED_ARGS = {"host": "api.example.com", "timespan": "PT25M", "group_by": "path", "metrics": "none",
              "with_status_set": True,
              "filters": [{"dim": "path", "values": ["example/v1/products"]}]}
READ_ONLY = [{"name": "error_rate", "annotations": {"readOnlyHint": True}},
             {"name": "seed_defaults", "annotations": {"readOnlyHint": False}},
             {"name": "bare_tool"}]


def target(kind="appears", **extra):
    predicate = {"kind": kind}
    for key in ("value", "when"):
        if key in extra:
            predicate[key] = extra.pop(key)
    base = {"server": SERVER, "tool": "error_rate", "arguments": FEED_ARGS,
            "select": "rows[*].status_set[*]", "starts_with": ["2"], "predicate": predicate}
    base.update(extra)
    return base


@pytest.fixture(autouse=True)
def allowed(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_SERVERS", "metrics-mcp, other-mcp")
    mcp._STATE.clear()
    yield
    mcp._STATE.clear()


def inline(refresh, key, call, tgt):
    refresh(key, call, tgt)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Server:
    """A fake MCP server: tools/list gives tools; each tools/call gives the next answer."""

    def __init__(self, *answers, tools=None):
        self.answers = list(answers)
        self.tools = READ_ONLY if tools is None else tools
        self.calls = []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        if tool == "tools/list":
            return self.tools
        value = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(value, Exception):
            raise value
        return value


def rows(*status_sets):
    return {"rows": [{"key": "p%d" % i, "requests": 1, "status_set": s} for i, s in enumerate(status_sets)],
            "group_by": "path"}


def run(server, tgt, clock, polls):
    """Poll polls times, a full interval apart, and return every wake line in order."""
    lines, old = [], None
    for _ in range(polls):
        snap = mcp.snapshot(server, tgt, clock=clock, start=inline)
        snap = mcp.snapshot(server, tgt, clock=clock, start=inline)
        if old is not None:
            lines.extend(mcp.diff(old, snap))
        old = mcp.advance(old or snap, snap)
        clock.now += mcp.interval_of(tgt)
    return lines


# validation

def test_the_feed_target_is_valid():
    mcp.validate(target(interval=1200))


@pytest.mark.parametrize("change,text", [
    ({"server": "elsewhere-mcp"}, "mcp server elsewhere-mcp is not wired to watchwire yet"),
    ({"server": "https://evil.example/mcp"}, "mcp server must be a server name, not an address. Wired now: metrics-mcp, other-mcp"),
    ({"tool": "a b"}, "mcp tool must be 1 to 64 characters"),
    ({"arguments": []}, "mcp arguments must be a JSON object"),
    ({"arguments": {"x": "y" * 5000}}, "at most 4000 characters"),
    ({"arguments": {"api_token": "x"}}, "mcp arguments may not carry a credential: api_token"),
    ({"arguments": {"opts": [{"Password": "x"}]}}, "may not carry a credential: Password"),
    ({"arguments": {"X-Api-Key": "x"}}, "may not carry a credential: X-Api-Key"),
    ({"arguments": {"pwd": "x"}}, "may not carry a credential: pwd"),
    ({"select": "rows[*]..x"}, "mcp select must be keys and [*] or [n]"),
    ({"select": "rows[x]"}, "mcp select must be keys and [*] or [n]"),
    ({"select": "a" * 200}, "mcp select must be 1 to 120 characters"),
    ({"starts_with": []}, "mcp starts_with must be a list"),
    ({"starts_with": [""]}, "mcp starts_with must be a list"),
    ({"predicate": {"kind": "grows"}}, "mcp predicate kind must be"),
    ({"predicate": {"kind": "above"}}, "mcp predicate value must be a number"),
    ({"predicate": {"kind": "appears", "value": 1}}, "mcp predicate appears takes only kind"),
    ({"predicate": {"kind": "expr", "when": "__import__('os')"}}, "mcp expr"),
    ({"predicate": {"kind": "expr", "when": "b > 1"}}, "mcp expr name must be one of a"),
    ({"interval": 60}, "mcp interval must be an integer 300 to 86400 seconds"),
    ({"interval": True}, "mcp interval must be an integer"),
])
def test_bad_targets_are_refused(change, text):
    tgt = target()
    tgt.update(change)
    with pytest.raises(ValueError, match=text.replace("[", r"\[").replace("]", r"\]").replace("*", r"\*")):
        mcp.validate(tgt)


@pytest.mark.real_availability
def test_no_server_is_allowed_when_the_list_is_unset(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_MCP_SERVERS")
    with pytest.raises(ValueError, match="welcome to ask: tell ops@node-a .* Wired now: none"):
        mcp.validate(target())
    assert availability.unavailable("mcp") == "WATCHWIRE_MCP_SERVERS is unset"


@pytest.mark.real_availability
def test_available_with_a_server_list_and_an_mcp_base(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_MCP_BASE", raising=False)
    monkeypatch.delenv("WATCHWIRE_PUBLIC_HOST", raising=False)
    assert availability.unavailable("mcp") == "no MCP base is set"
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://example.test")
    assert availability.unavailable("mcp") is None


def test_select_paths():
    value = {"rows": [{"s": [1, 2]}, {"s": [3]}, {"t": 9}], "n": 4}
    assert mcp.pick(value, mcp.parse_select("rows[*].s[*]")) == [1, 2, 3]
    assert mcp.pick(value, mcp.parse_select("rows[*].s")) == [[1, 2], [3]]
    assert mcp.pick(value, mcp.parse_select("rows[1].s[0]")) == [3]
    assert mcp.pick(value, mcp.parse_select("n")) == [4]
    assert mcp.pick(value, mcp.parse_select("missing[*].x")) == []
    assert mcp.pick([[1], [2]], mcp.parse_select("[*][*]")) == [1, 2]


# the read-only gate

def test_a_tool_marked_read_only_passes():
    mcp.check_read_only(Server(rows()), target())


@pytest.mark.parametrize("tool,text", [("seed_defaults", "not marked readOnlyHint true"),
                                       ("bare_tool", "not marked readOnlyHint true"),
                                       ("absent", "is not listed")])
def test_a_tool_not_marked_read_only_is_refused(tool, text):
    with pytest.raises(ValueError, match=text):
        mcp.check_read_only(Server(rows()), target(tool=tool))


def test_the_gate_runs_before_every_call_and_a_write_tool_is_never_called():
    clock, server = Clock(), Server(rows())
    run(server, target(), clock, 2)
    kinds = [tool for tool, _ in server.calls]
    assert kinds == ["tools/list", "tools/call", "tools/list", "tools/call"]
    server.tools = [{"name": "error_rate", "annotations": {"readOnlyHint": False}}]
    server.calls.clear()
    run(server, target(), clock, 3)
    assert [tool for tool, _ in server.calls] == ["tools/list"] * 3


def test_the_call_carries_the_watch_arguments():
    server = Server(rows())
    run(server, target(), Clock(), 1)
    assert server.calls[1] == ("tools/call", {"server": SERVER, "tool": "error_rate",
                                              "arguments": FEED_ARGS})


# predicates and wakes

def test_feed_wakes_once_when_a_2xx_appears():
    clock = Clock()
    server = Server(rows(), rows([503]), rows([503, 200]), rows([200]), rows())
    lines = run(server, target(), clock, 5)
    assert lines == ['MCP call metrics-mcp/error_rate: now appears, value [200]',
                     'MCP call metrics-mcp/error_rate: no longer appears, value []']


def test_a_watch_added_while_it_holds_arms_silently():
    assert run(Server(rows([200])), target(), Clock(), 3) == []


def test_changes_wakes_on_a_new_answer_only():
    server = Server({"n": 1}, {"n": 1}, {"n": 2})
    lines = run(server, {"server": SERVER, "tool": "error_rate", "predicate": {"kind": "changes"}},
                Clock(), 3)
    assert lines == ['MCP call metrics-mcp/error_rate: changed, value {"n": 2}']


def test_above_and_expr():
    tgt = {"server": SERVER, "tool": "error_rate", "select": "rows[*].requests",
           "predicate": {"kind": "above", "value": 10}}
    assert run(Server({"rows": [{"requests": 5}]}, {"rows": [{"requests": 50}]}), tgt, Clock(), 2) == [
        "MCP call metrics-mcp/error_rate: now above 10, value [50]"]
    mcp._STATE.clear()
    tgt["predicate"] = {"kind": "expr", "when": "a * 2 >= 100"}
    assert run(Server({"rows": [{"requests": 5}]}, {"rows": [{"requests": 50}]}), tgt, Clock(), 2) == [
        "MCP call metrics-mcp/error_rate: now expr a * 2 >= 100, value [50]"]


# failures

def test_an_error_is_never_arrival_and_three_wake_once():
    clock = Clock()
    server = Server(rows(), RuntimeError("boom"), RuntimeError("boom"), RuntimeError("boom"),
                    RuntimeError("boom"), rows())
    lines = run(server, target(), clock, 6)
    assert lines == ["MCP call metrics-mcp/error_rate failing: boom",
                     "MCP call metrics-mcp/error_rate reading again"]


def test_a_value_that_is_not_a_number_is_a_failure_never_a_change():
    tgt = {"server": SERVER, "tool": "error_rate", "predicate": {"kind": "above", "value": 1}}
    lines = run(Server(5, "x", "x", "x"), tgt, Clock(), 4)
    assert lines == ["MCP call metrics-mcp/error_rate failing: mcp value is not a number; narrow it with select"]


def test_a_throttle_stops_the_watch():
    clock = Clock()
    server = Server(rows(), mcp.Throttled("status 429 from metrics-mcp"))
    tgt = target()
    mcp.snapshot(server, tgt, clock=clock, start=inline)
    clock.now += 3600
    mcp.snapshot(server, tgt, clock=clock, start=inline)
    with pytest.raises(mcp.Throttled) as info:
        mcp.snapshot(server, tgt, clock=clock, start=inline)
    assert engine.is_429(info.value)


def test_default_call_turns_a_429_into_throttled(monkeypatch):
    from watchwire_mcp import mcpcall

    def refuse(mount):
        raise urllib.error.HTTPError("https://x/" + mount, 429, "Too Many Requests", {}, None)
    monkeypatch.setattr(mcpcall, "client_for", refuse)
    with pytest.raises(mcp.Throttled):
        mcp.default_call("tools/list", {"server": SERVER})


def test_default_call_refuses_a_server_off_the_list_and_any_other_method():
    with pytest.raises(ValueError, match="not allowed"):
        mcp.default_call("tools/list", {"server": "elsewhere-mcp"})
    with pytest.raises(ValueError, match="tools/list or tools/call"):
        mcp.default_call("resources/read", {"server": SERVER})


# logging

def test_runs_log_the_outcome_without_the_answer_or_the_error_text(caplog):
    caplog.set_level(logging.INFO, logger="watchwire_mcp.adapters.mcp")
    clock = Clock()
    run(Server(rows(["secret-200"]), RuntimeError("private detail")), target(), clock, 2)
    text = caplog.text
    assert re.search(r"mcp call ok server=metrics-mcp tool=error_rate holds=\S+ ms=\d+", text)
    assert "mcp call failed server=metrics-mcp tool=error_rate error=RuntimeError fails=1" in text
    assert "secret-200" not in text and "private detail" not in text


def test_a_throttled_run_logs_one_warning_with_the_identity_and_never_the_error_text(caplog):
    caplog.set_level(logging.INFO, logger="watchwire_mcp.adapters.mcp")

    def call(method, args):
        if method == "tools/list":
            return READ_ONLY
        raise mcp.Throttled("status 429: throttle-text-never-logged")

    mcp.snapshot(call, target(), clock=Clock(), start=inline)
    records = [r for r in caplog.records if r.name == "watchwire_mcp.adapters.mcp"]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert re.fullmatch(r"mcp call throttled server=metrics-mcp tool=error_rate ms=\d+", records[0].getMessage())
    assert "throttle-text-never-logged" not in caplog.text


@pytest.mark.parametrize("bad", ["zz name", "zz\nname", "zz" + "a" * 63])
def test_a_bad_tool_name_logs_invalid_and_never_the_name(caplog, bad):
    """validate refuses such a name before any run, so this drives the log site directly."""
    caplog.set_level(logging.INFO, logger="watchwire_mcp.adapters.mcp")
    tgt = target(tool=bad)
    key = mcp._key(tgt)
    mcp._STATE[key] = {"fails": 0, "error": None, "running": True}
    mcp._refresh(key, Server(rows(["x"])), tgt)
    records = [r for r in caplog.records if r.name == "watchwire_mcp.adapters.mcp"]
    assert [re.sub(r"ms=\d+", "ms=N", r.getMessage()) for r in records] == [
        "mcp call failed server=metrics-mcp tool=<invalid> error=ValueError fails=1 ms=N"]
    assert "zz" not in caplog.text


# watch_add

@pytest.fixture
def add(tmp_path):
    from watchwire_mcp import server
    from watchwire_mcp.store import Store
    store = Store(str(tmp_path / "w.db"))
    return store, server.build_server(store)._tool_manager.get_tool("watch_add").fn.__wrapped__


OWNER = "a@node-b"


def test_watch_add_previews_a_read_only_tool_and_stores_nothing(add, monkeypatch):
    store, watch_add = add
    monkeypatch.setattr(mcp, "default_call", Server(rows()))
    preview = watch_add(watch_id="feed", source="mcp", target=target(interval=1200), owner=OWNER)
    assert preview["confirmation_required"] is True
    assert store.list(OWNER, state="all") == []
    watch_add(watch_id="feed", source="mcp", target=target(interval=1200), owner=OWNER, confirmed=True)
    assert [w["id"] for w in store.list(OWNER, state="all")] == ["feed"]


def test_watch_add_refuses_a_tool_that_is_not_read_only(add, monkeypatch):
    store, watch_add = add
    monkeypatch.setattr(mcp, "default_call", Server(rows()))
    with pytest.raises(ValueError, match="mcp tool seed_defaults is not marked readOnlyHint true on metrics-mcp"):
        watch_add(watch_id="w", source="mcp", target=target(tool="seed_defaults"), owner=OWNER, confirmed=True)
    assert store.list(OWNER, state="all") == []


def test_watch_add_names_a_server_that_does_not_answer(add, monkeypatch):
    store, watch_add = add

    def down(tool, args):
        raise ConnectionError("refused")
    monkeypatch.setattr(mcp, "default_call", down)
    with pytest.raises(ValueError, match="mcp server metrics-mcp did not list its tools: ConnectionError"):
        watch_add(watch_id="w", source="mcp", target=target(), owner=OWNER, confirmed=True)


def test_watch_add_shows_the_http_status_of_a_server_that_refuses(add, monkeypatch):
    _, watch_add = add

    def closed(tool, args):
        raise urllib.error.HTTPError("https://x.example/secret-path", 403, "Forbidden", None, None)
    monkeypatch.setattr(mcp, "default_call", closed)
    with pytest.raises(ValueError, match="metrics-mcp did not list its tools: HTTPError 403$"):
        watch_add(watch_id="w", source="mcp", target=target(), owner=OWNER, confirmed=True)


def test_watch_add_refuses_an_unknown_target_key(add):
    _, watch_add = add
    with pytest.raises(ValueError, match="unknown key"):
        watch_add(watch_id="w", source="mcp", target=target(url="https://x"), owner=OWNER)


def test_a_run_still_going_is_not_started_twice():
    clock, started = Clock(), []
    tgt = target()
    for _ in range(3):
        mcp.snapshot(Server(rows()), tgt, clock=clock, start=lambda *a: started.append(a))
        clock.now += 3600
    assert len(started) == 1
