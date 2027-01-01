import asyncio
import hashlib
import http.client
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
from contextlib import closing, suppress

import log_checks
import pytest
import uvicorn
from mcp import ClientSession

import sdk_names
from watchwire_mcp import availability, config, sdk, server
from watchwire_mcp.store import SOURCES, Store

OWNER_A = "a@node-b"
OWNER_B = "b@node-a"
TOKEN = "test-token-" + "1" * 21
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_HASH = hashlib.sha256(TOKEN.encode("utf-8")).hexdigest()


def exact(text):
    return "^" + re.escape(text) + "$"


OWNER_REFUSED = exact("owner host not served: a@other. Served here: node-a or node-b. "
                      "WATCHWIRE_HOSTS adds a host; to get one added, ask ops@node-a")


@pytest.fixture(autouse=True)
def default_config(monkeypatch):
    """Every test starts from the default settings; a test that needs another value sets it."""
    for name in ("WATCHWIRE_ISAAC_ROOT",
                 "WATCHWIRE_WHISPER_SERVICES", "WATCHWIRE_BIND", "WATCHWIRE_ADMIN_TOKEN",
                 "WATCHWIRE_AGENT_URL", "WATCHWIRE_RELAY_BEARER", "WATCHWIRE_PROBE_HOSTS",
                 "WATCHWIRE_PROBE_BASIC_AUTH", "WATCHWIRE_MCP_BASE", "WATCHWIRE_PUBLIC_HOST"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "w.db"))


@pytest.fixture
def mcp(store):
    return server.build_server(store)


def tool(mcp, name):
    """The plain function under a tool. A tool that may wait runs it on a worker thread."""
    fn = mcp._tool_manager.get_tool(name).fn
    return getattr(fn, "__wrapped__", fn)


def jira(store, wid="w1", owner=OWNER_A):
    return store.add(wid, "jira", {"key": "X-1"}, owner, days=7, now=1000)


def free_port():
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def call(url, headers, name, args):
    async with sdk_names.open_http(url, headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await session.call_tool(name, args)


def tool_call(name, args):
    return json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                       "params": {"name": name, "arguments": args}}).encode()


def raw_post(url, body, headers, chunked=False):
    """Status, headers and text of one POST: an MCP client library would hide the status."""
    port = int(url.split(":")[2].split("/")[0])
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", **headers}
    try:
        if chunked:
            parts = iter([body[i:i + 7] for i in range(0, len(body), 7)])
            conn.request("POST", "/mcp", body=parts, headers=headers, encode_chunked=True)
        else:
            conn.request("POST", "/mcp", body=body, headers=headers)
        answer = conn.getresponse()
        return answer.status, answer.headers, answer.read().decode()
    finally:
        conn.close()


def test_conformity(mcp):
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert len(tools) == 9
    assert names == {"watch_sources", "watch_list", "watch_events", "watch_now", "watch_add", "watch_edit",
                     "watch_tick", "watch_remove", "watch_report"}
    reads = {"watch_sources", "watch_list", "watch_events", "watch_now"}
    writes = {"watch_add", "watch_edit", "watch_tick", "watch_remove", "watch_report"}
    for t in tools:
        assert t.annotations.title
        assert sdk_names.hint(t.annotations, "read_only") is (t.name in reads)
        assert len(t.description) <= 2048
        assert "WHEN to use:" in t.description
        if t.name in writes:
            assert "WRITE GUARD:" in t.description
        for prop, schema in sdk_names.schema(t)["properties"].items():
            assert "description" in schema, (t.name, prop)
            assert re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", prop)
    confirmed = {t.name for t in tools if "confirmed" in sdk_names.schema(t)["properties"]}
    assert confirmed == writes


def test_instructions_say_no_expiry_unless_days_given(mcp):
    assert "A watch of any source, chat included, never expires unless watch_add is given days" \
        in mcp.instructions


def test_watch_add_days_description_says_omit_for_no_expiry(mcp):
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    description = sdk_names.schema(tools["watch_add"])["properties"]["days"]["description"]
    assert "Omit for no expiry" in description
    assert "any source including chat" in description


def test_agents_are_sent_to_a_timer_before_a_session_loop(mcp):
    texts = [mcp.instructions] + [mcp._tool_manager.get_tool(name).description
                                  for name in ("watch_sources", "watch_add")]
    for text in texts:
        assert "/loop" in text and "timer" in text
    assert "/loop" in server.USE_FOR["timer"]


def test_instructions_fit_and_name_everything(mcp):
    text = mcp.instructions
    assert len(text) <= 2048
    for name in ("watch_sources", "watch_list", "watch_events", "watch_now", "watch_add", "watch_edit", "watch_tick", "watch_remove",
                 "watch_report"):
        assert name in text
    assert "mcp-admin-token" in text
    assert "confirmed=True" in text
    assert "S2" in text
    assert "process" in text


def test_source_fields_match_adapters(monkeypatch):
    assert set(server.SOURCE_FIELDS) == set(server.SOURCES)
    from watchwire_mcp import watch

    for source in server.SOURCES:
        required, optional = server.SOURCE_FIELDS[source]
        if source == "chat":
            assert set(required) == {"id"}
            assert set(optional) == set(watch.KEYS) | {"operator_ids", "poll_seconds"}
            continue
        path = os.path.join(APP_DIR, "watchwire_mcp", "adapters", source + ".py")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        found_optional = set(re.findall(r'target\.get\("(\w+)"', text))
        # a subscript under an "if target.get(k)" guard is optional, not required
        found_required = set(re.findall(r'target\["(\w+)"\]', text)) - found_optional
        assert found_required == set(required), source
        assert found_optional == set(optional), source


def test_watch_sources_lists_all_nineteen(mcp):
    result = tool(mcp, "watch_sources")()
    assert result["count"] == 19
    names = [s["source"] for s in result["sources"]]
    assert names == sorted(names)
    for entry in result["sources"]:
        required, optional = server.SOURCE_FIELDS[entry["source"]]
        assert entry["required"] == sorted(required)
        assert entry["optional"] == sorted(optional)
        assert entry["use_for"] == server.USE_FOR[entry["source"]]
    assert set(server.USE_FOR) == set(SOURCES)
    assert result["no_fit"].startswith("Nothing fits, or it is not set up here yet? You are welcome to ask: tell ops@node-a ")


def test_watch_list_owner_state_limit_no_cursor(store, mcp):
    jira(store, "a1", OWNER_A)
    jira(store, "a2", OWNER_A)
    jira(store, "b1", OWNER_B)
    store.apply_cursor("a1", {"closed": True})
    watch_list = tool(mcp, "watch_list")
    active = watch_list(OWNER_A)
    assert [w["id"] for w in active["watches"]] == ["a2"]
    assert active["count"] == 1
    every = watch_list(OWNER_A, state="all")
    assert every["count"] == 2
    assert len(every["watches"]) == 2
    limited = watch_list(OWNER_A, state="all", limit=1)
    assert len(limited["watches"]) == 1
    for w in every["watches"] + limited["watches"]:
        assert "cursor" not in w
    assert "b1" not in {w["id"] for w in every["watches"]}


def test_watch_list_refusals(mcp):
    watch_list = tool(mcp, "watch_list")
    with pytest.raises(ValueError, match=OWNER_REFUSED):
        watch_list("a@other")
    with pytest.raises(ValueError, match=exact("limit must be 1 to 200")):
        watch_list(OWNER_A, limit=0)
    with pytest.raises(ValueError, match=exact("limit must be 1 to 200")):
        watch_list(OWNER_A, limit=201)
    with pytest.raises(ValueError, match=exact("bad state: bogus")):
        watch_list(OWNER_A, state="bogus")


def test_watch_events_pages(store, mcp):
    jira(store, "e1")
    store.record_events("e1", [("k", "s%d" % i) for i in range(5)], now=1000)
    events = tool(mcp, "watch_events")
    first = events("e1", since=0, limit=2)
    assert len(first["events"]) == 2
    assert first["truncated"] is True
    assert first["watch_id"] == "e1"
    second = events("e1", since=first["next_seq"])
    assert len(second["events"]) == 3
    assert second["truncated"] is False


def test_watch_events_refusals(store, mcp):
    jira(store, "e2")
    events = tool(mcp, "watch_events")
    with pytest.raises(ValueError, match=exact("no such watch: nope")):
        events("nope")
    with pytest.raises(ValueError, match=exact("since must be 0 or more")):
        events("e2", since=-1)
    with pytest.raises(ValueError, match=exact("limit must be 1 to 200")):
        events("e2", limit=0)
    with pytest.raises(ValueError, match=exact("limit must be 1 to 200")):
        events("e2", limit=201)
    with pytest.raises(ValueError, match=exact("since must be at most %d" % server.MAX_SINCE)):
        events("e2", since=10 ** 30)


def test_watch_add_refuses_days_out_of_range_by_name(store, mcp):
    add = tool(mcp, "watch_add")
    for days in (1e308, 3651, 0):
        with pytest.raises(ValueError, match="^days must be a positive number of at most 3650: "):
            add(watch_id="d1", source="jira", target={"key": "X-1"}, owner=OWNER_A, days=days, confirmed=True)
    assert store.list(OWNER_A, state="all") == []


def test_watch_add_refuses_a_check_kind_that_is_not_text(store, mcp):
    add = tool(mcp, "watch_add")
    with pytest.raises(ValueError, match="^unknown check kind: \\['x'\\]$"):
        add(watch_id="k1", source="process", target={"node": "node-a", "checks": [
            {"name": "x", "kind": ["x"]}]}, owner=OWNER_A, confirmed=True)


def test_watch_add_preview_changes_nothing(store, mcp):
    result = tool(mcp, "watch_add")(watch_id="p1", source="jira", target={"key": "X-1"},
                                    owner=OWNER_A)
    assert result["confirmation_required"] is True
    assert result["action"] == "add watch"
    assert isinstance(result["consequence"], str)
    assert result["target"]["watch_id"] == "p1"
    assert result["target"]["source"] == "jira"
    assert result["target"]["owner"] == OWNER_A
    assert store.list(OWNER_A, state="all") == []


def test_watch_add_confirmed_adds(store, mcp):
    add = tool(mcp, "watch_add")
    jira_result = add(watch_id="j1", source="jira", target={"key": "X-1"}, owner=OWNER_A,
                      confirmed=True)
    assert "cursor" not in jira_result["added"]
    assert jira_result["added"]["expires"] is None
    chat_result = add(watch_id="c1", source="chat", target={"id": "room-1"}, owner=OWNER_A,
                      days=9, confirmed=True)
    assert "cursor" not in chat_result["added"]
    assert chat_result["added"]["expires"] is not None
    assert store.get("j1")["owner"] == OWNER_A
    assert store.get("c1")["owner"] == OWNER_A


def test_watch_add_takes_servicenow_fields(store, mcp):
    tool(mcp, "watch_add")(watch_id="sn1", source="servicenow",
                           target={"table": "incident", "sys_id": "4f1c2e9a8b7d6c5e4f3a2b1c0d9e8f7a", "fields": ["state"]},
                           owner=OWNER_A, confirmed=True)
    assert store.get("sn1")["target"]["fields"] == ["state"]


def test_watch_add_refuses_bad_http_probe_target(store, mcp):
    add = tool(mcp, "watch_add")
    target = {"url": "https://probe.example.test/x", "when": {"op": "eq", "value": "1"},
              "json_path": "a"}
    with pytest.raises(ValueError) as exc:
        add("http_probe", target, OWNER_A, "p1", confirmed=True)
    assert str(exc.value) == "probe host not allowed: probe.example.test"
    with pytest.raises(KeyError):
        store.get("p1")


def test_watch_add_refuses_a_bad_mail_target(store, mcp):
    with pytest.raises(ValueError, match="mail query may not hold a double quote"):
        tool(mcp, "watch_add")("mail", {"query": 'subject:"a"'}, OWNER_A, "m1", confirmed=True)
    assert store.list(OWNER_A, "all") == []


def test_watch_add_refuses_a_github_target_without_pr(store, mcp):
    with pytest.raises(ValueError) as exc:
        tool(mcp, "watch_add")(watch_id="g1", source="github",
                               target={"repo": "example-org/example-web"}, owner=OWNER_A,
                               confirmed=True)
    assert str(exc.value) == "github pr watch needs pr"
    with pytest.raises(KeyError):
        store.get("g1")


def test_watch_add_previews_a_github_release_target(store, mcp):
    result = tool(mcp, "watch_add")(watch_id="g2", source="github",
                                    target={"repo": "example-org/example-web", "kind": "release"},
                                    owner=OWNER_A)
    assert result["confirmation_required"] is True
    assert store.list(OWNER_A, state="all") == []


def test_watch_sources_github_entry_names_kinds(mcp):
    result = tool(mcp, "watch_sources")()
    entry = next(s for s in result["sources"] if s["source"] == "github")
    assert entry["required"] == ["repo"]
    assert entry["optional"] == ["events", "interval", "issue", "kind", "pr", "skip_actors"]


def test_watch_add_refusals(store, mcp):
    add = tool(mcp, "watch_add")
    store.add("dup", "jira", {"key": "X-1"}, OWNER_A, days=7, now=1000)
    cases = [
        (dict(watch_id="a b", source="jira", target={"key": "X-1"}, owner=OWNER_A),
         "watch id must be 1 to 64 characters of letters, digits, _ . : -"),
        (dict(watch_id="x" * 65, source="jira", target={"key": "X-1"}, owner=OWNER_A),
         "watch id must be 1 to 64 characters of letters, digits, _ . : -"),
        (dict(watch_id="u1", source="nope", target={"key": "X-1"}, owner=OWNER_A),
         "unknown source: nope"),
        (dict(watch_id="o1", source="jira", target={"key": "X-1"}, owner="a@other"),
         "owner host not served: a@other. Served here: node-a or node-b. WATCHWIRE_HOSTS adds a host; "
         "to get one added, ask ops@node-a"),
        (dict(watch_id="m1", source="jira", target={}, owner=OWNER_A),
         "target missing: key"),
        (dict(watch_id="k1", source="jira", target={"key": "X-1", "zzz": 2, "extra": 1},
              owner=OWNER_A),
         "target has unknown key(s): extra, zzz"),
        (dict(watch_id="s1", source="servicenow",
              target={"table": "incident", "sys_id": "4f1c2e9a8b7d6c5e4f3a2b1c0d9e8f7a", "fields": ["state", "state"]},
              owner=OWNER_A),
         "fields: a name appears twice"),
        (dict(watch_id="dup", source="jira", target={"key": "X-1"}, owner=OWNER_A),
         "watch already exists: dup"),
    ]
    for kwargs, message in cases:
        for confirmed in (False, True):
            with pytest.raises(ValueError, match=exact(message)):
                add(confirmed=confirmed, **kwargs)
    assert [w["id"] for w in store.list(OWNER_A, state="all")] == ["dup"]


def test_watch_add_with_days_expires(store, mcp):
    result = tool(mcp, "watch_add")(watch_id="j2", source="jira", target={"key": "X-1"},
                                    owner=OWNER_A, days=2, confirmed=True)
    assert result["added"]["expires"] is not None


def test_watch_add_preview_echoes_no_days(store, mcp):
    result = tool(mcp, "watch_add")(watch_id="j3", source="jira", target={"key": "X-1"},
                                    owner=OWNER_A)
    assert result["confirmation_required"] is True
    assert result["target"]["days"] is None


def test_watch_add_days_refused_when_confirmed(store, mcp):
    with pytest.raises(ValueError, match="^days must be a positive number"):
        tool(mcp, "watch_add")(watch_id="d0", source="jira", target={"key": "X-1"},
                               owner=OWNER_A, days=0, confirmed=True)
    assert store.list(OWNER_A, state="all") == []


def test_watch_remove_preview_then_confirmed(store, mcp):
    jira(store, "r1")
    remove = tool(mcp, "watch_remove")
    preview = remove("r1", OWNER_A)
    assert preview["confirmation_required"] is True
    assert store.get("r1")["id"] == "r1"
    assert remove("r1", OWNER_A, confirmed=True) == {"removed": "r1"}
    with pytest.raises(KeyError):
        store.get("r1")
    with pytest.raises(ValueError, match=exact("no such watch: r1")):
        remove("r1", OWNER_A, confirmed=True)


def test_watch_remove_logs_what_went_and_whose_it_was(store, mcp, caplog):
    jira(store)
    remove = tool(mcp, "watch_remove")
    caplog.set_level(logging.INFO, logger=server.log.name)
    remove("w1", OWNER_A)
    assert "watch removed" not in caplog.text
    remove("w1", OWNER_A, confirmed=True)
    assert "watch removed id=w1 source=jira owner=%s" % OWNER_A in caplog.text
    assert "X-1" not in caplog.text


def test_watch_remove_owner_mismatch(store, mcp):
    jira(store, "r2")
    remove = tool(mcp, "watch_remove")
    for confirmed in (False, True):
        with pytest.raises(ValueError, match=exact("owner does not match: r2")):
            remove("r2", OWNER_B, confirmed=confirmed)
    assert store.get("r2")["owner"] == OWNER_A


def test_watch_remove_clears_events(store, mcp):
    jira(store, "e3")
    store.record_events("e3", [("k", "old")], now=1000)
    tool(mcp, "watch_remove")("e3", OWNER_A, confirmed=True)
    jira(store, "e3")
    assert store.events("e3")["events"] == []


def test_bearer_is_valid():
    gate = server.AdminTokenGate(TOKEN_HASH)
    for header in (None, "", "Basic x", "Bearer ", "Bearer wrong"):
        assert gate.bearer_is_valid(header) is False
    for header in ("Bearer " + TOKEN, "Bearer  " + TOKEN + " "):
        assert gate.bearer_is_valid(header) is True


def test_admin_token_reads_the_named_entry():
    seen = []

    def fake(name):
        seen.append(name)
        return TOKEN

    assert server.admin_token(get_secret=fake) == TOKEN
    assert seen == ["mcp-admin-token"]
    for value in ("", None):
        with pytest.raises(RuntimeError, match=exact("admin token unavailable")):
            server.admin_token(get_secret=lambda name, v=value: v)

    def boom(name):
        raise OSError("vault locked")

    with pytest.raises(RuntimeError, match=exact("admin token unavailable")):
        server.admin_token(get_secret=boom)


def test_gate_refuses_every_tool_without_bearer(store, mcp):
    gate = server.AdminTokenGate(TOKEN_HASH)
    gate.install(mcp)
    calls = [
        ("watch_sources", {}),
        ("watch_list", {"owner": OWNER_A}),
        ("watch_events", {"watch_id": "x"}),
        ("watch_add", {"watch_id": "g1", "source": "jira", "target": {"key": "X-1"},
                       "owner": OWNER_A, "confirmed": True}),
        ("watch_remove", {"watch_id": "g1", "owner": OWNER_A, "confirmed": True}),
        ("watch_report", {"node": "node-a", "report": {"nginx": True}, "confirmed": True}),
    ]
    for name, args in calls:
        with pytest.raises(sdk_names.ToolError) as info:
            asyncio.run(mcp.call_tool(name, args))
        assert server.AdminTokenGate.REFUSAL in str(info.value)
    assert gate.checks_performed == 6
    assert store.list(OWNER_A, state="all") == []
    assert store.get_report("node-a") is None


def test_gate_allows_with_bearer(mcp):
    gate = server.AdminTokenGate(TOKEN_HASH)
    gate.install(mcp)

    async def run():
        gate.bearer_valid.set(True)
        return await mcp.call_tool("watch_sources", {})

    asyncio.run(run())
    assert gate.checks_performed == 1


def test_socket_refuses_tokenless_and_serves_bearer(store, monkeypatch):
    port = free_port()
    monkeypatch.setenv("WATCHWIRE_PORT", str(port))
    mcp = server.build_server(store)
    gate = server.AdminTokenGate(TOKEN_HASH)
    app = server.build_http_app(mcp, gate)
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    try:
        deadline = time.time() + 10
        while not uv.started and time.time() < deadline:
            time.sleep(0.05)
        assert uv.started
        url = "http://127.0.0.1:%d/mcp" % port
        add_args = {"watch_id": "sock1", "source": "jira", "target": {"key": "X-1"},
                    "owner": OWNER_A, "confirmed": True}

        for headers in ({}, {"Authorization": "Bearer wrong"}):
            for name, args in [("watch_sources", {}), ("watch_add", add_args), ("watch_report", {
                    "node": "node-a", "report": {"nginx": True}, "confirmed": True})]:
                status, answer_headers, text = raw_post(url, tool_call(name, args), headers)
                assert status == 403
                assert "www-authenticate" not in answer_headers
                assert json.loads(text) == {"jsonrpc": "2.0", "id": 7, "error": {
                    "code": -32001, "message": server.AdminTokenGate.REFUSAL}}
        assert gate.checks_performed == 0
        assert store.list(OWNER_A, state="all") == []
        assert store.get_report("node-a") is None
        listing = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
        for chunked in (False, True):
            status, _, text = raw_post(url, listing, {}, chunked)
            assert status == 200
            assert "watch_sources" in text

        headers = {"Authorization": "Bearer " + TOKEN}
        served = asyncio.run(call(url, headers, "watch_sources", {}))
        assert sdk_names.is_error(served) is False
        assert "19" in served.content[0].text
        added = asyncio.run(call(url, headers, "watch_add", add_args))
        assert sdk_names.is_error(added) is False
        assert store.get("sock1")["owner"] == OWNER_A
        assert gate.checks_performed == 2
    finally:
        uv.should_exit = True
        thread.join(timeout=10)


def gate_answer(gate, body, path="/mcp", headers=()):
    """What the gate sends for one tokenless POST, and the bodies the app underneath got."""
    reached, sent = [], []

    async def app(scope, receive, send):
        reached.append((await receive())["body"])

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": path, "headers": list(headers)}
    asyncio.run(gate.middleware(app)(scope, receive, send))
    return sent, reached


@pytest.mark.parametrize("body", [
    tool_call("watch_sources", {}), tool_call("no_such_tool", {}),
    b'{"method": "tools/call", "params": null}', b'[{"method": "ping"}, {"method": "tools/call"}]'])
def test_every_tokenless_tool_call_is_refused_before_the_transport(body):
    sent, reached = gate_answer(server.AdminTokenGate(TOKEN_HASH), body)
    assert sent[0]["status"] == 403
    assert reached == []


@pytest.mark.parametrize("body", [
    b"", b"{", b"\xff\xfe", b"[" * 100000, b"5", b'{"method": "initialize"}', b'{"method": "tools/list"}'])
def test_any_other_tokenless_body_is_passed_on_whole(body):
    sent, reached = gate_answer(server.AdminTokenGate(TOKEN_HASH), body)
    assert sent == []
    assert reached == [body]


def test_the_403_covers_only_the_mcp_path():
    body = tool_call("watch_sources", {})
    sent, reached = gate_answer(server.AdminTokenGate(TOKEN_HASH), body, path="/whisper/deliver")
    assert sent == []
    assert reached == [body]


def test_a_tool_call_with_the_bearer_is_passed_on():
    body = tool_call("watch_sources", {})
    header = (b"authorization", b"Bearer " + TOKEN.encode())
    sent, reached = gate_answer(server.AdminTokenGate(TOKEN_HASH), body, headers=[header])
    assert sent == []
    assert reached == [body]


def test_log_tool_calls_never_logs_arguments(store, caplog):
    mcp = server.build_server(store)
    gate = server.AdminTokenGate(TOKEN_HASH)
    server.build_http_app(mcp, gate)
    caplog.set_level(logging.INFO, logger="watchwire_mcp")

    async def run():
        gate.bearer_valid.set(True)
        await mcp.call_tool("watch_sources", {})
        try:
            await mcp.call_tool("watch_events", {"watch_id": "secret-id-xyz"})
        except Exception:
            pass

    asyncio.run(run())
    messages = [r.getMessage() for r in caplog.records]
    assert any("tool watch_sources ok" in m for m in messages)
    assert any("tool watch_events failed error=ValueError" in m for m in messages)
    assert not any("secret-id-xyz" in m for m in messages)


def test_build_server_allowed_hosts_and_stateless(store, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", "watch.example.test,127.0.0.1:1")
    mcp = server.build_server(store)
    assert sdk_names.transport_security(mcp).allowed_hosts == ["watch.example.test", "127.0.0.1:1"]
    assert sdk_names.transport_security(mcp).enable_dns_rebinding_protection is True
    assert sdk_names.answers_without_session(server.build_http_app(mcp, server.AdminTokenGate(TOKEN_HASH)),
                                             "watch.example.test") is True


def test_main_fails_closed_without_token(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(config, "setup_logging", lambda: None)

    def raiser(get_secret=None):
        raise RuntimeError("admin token unavailable")

    monkeypatch.setattr(server, "admin_token", raiser)
    db = tmp_path / "w.db"
    monkeypatch.setenv("WATCHWIRE_DB", str(db))
    caplog.set_level(logging.ERROR, logger="watchwire_mcp")
    with pytest.raises(SystemExit) as info:
        server.main()
    assert info.value.code == 1
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert not db.exists()


def test_import_is_lazy():
    banned = ["watchwire_mcp.engine", "watchwire_mcp.watch", "watchwire_mcp.mcpcall",
              "vault_secrets", "watchwire_mcp.poller", "watchwire_mcp.wake"]
    code = ("import sys; sys.path.insert(0, %r); import watchwire_mcp.server; "
            "print([m for m in %r if m in sys.modules])" % (APP_DIR, banned))
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                         check=True)
    assert out.stdout.strip() == "[]"


def test_watch_id_rule_accepts_one_char_and_punctuation(store, mcp):
    add = tool(mcp, "watch_add")
    for wid in ("a", "w.1:2_3-x"):
        added = add(watch_id=wid, source="jira", target={"key": "X-1"}, owner=OWNER_A,
                    confirmed=True)
        assert added["added"]["id"] == wid
    assert {w["id"] for w in store.list(OWNER_A, state="all")} == {"a", "w.1:2_3-x"}


def test_watch_add_target_must_be_object(store, mcp):
    add = tool(mcp, "watch_add")
    for confirmed in (False, True):
        with pytest.raises(ValueError, match=exact("target must be a JSON object")):
            add(watch_id="t1", source="jira", target=[], owner=OWNER_A, confirmed=confirmed)
    assert store.list(OWNER_A, state="all") == []


def test_watch_add_preview_content_is_exact(store, mcp):
    result = tool(mcp, "watch_add")(watch_id="p2", source="jira", target={"key": "X-1"},
                                    owner=OWNER_A, days=3)
    assert isinstance(result["consequence"], str)
    assert result["consequence"].strip()
    assert "whisper" in result["consequence"]
    assert result["target"] == {"watch_id": "p2", "source": "jira", "owner": OWNER_A,
                                "target": {"key": "X-1"}, "days": 3, "instructions": None, "once": False}


def test_watch_remove_preview_content_is_exact(store, mcp):
    jira(store, "rp")
    preview = tool(mcp, "watch_remove")("rp", OWNER_A)
    assert preview["target"] == {"watch_id": "rp", "owner": OWNER_A, "source": "jira"}
    assert "stored events" in preview["consequence"]


def test_limit_200_is_accepted_by_list_and_events(store, mcp):
    jira(store, "l200")
    store.record_events("l200", [("k", "s")], now=1000)
    assert tool(mcp, "watch_list")(OWNER_A, state="all", limit=200)["count"] == 1
    assert len(tool(mcp, "watch_events")("l200", limit=200)["events"]) == 1


def test_build_server_origins_and_version(store, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", "watch.example.test,127.0.0.1:1")
    mcp = server.build_server(store)
    assert sdk_names.transport_security(mcp).allowed_origins == [
        "https://watch.example.test", "https://127.0.0.1:1", "http://watch.example.test", "http://127.0.0.1:1"]
    assert sdk_names.server_version(mcp) == "0.5.17"


def test_admin_token_reads_vault_from_services_path_at_end(monkeypatch):
    services = os.path.expanduser("~/ai/claude-isaac/security/node-vault-mcp/services")
    calls = []

    def get_secret_value(name):
        calls.append(name)
        return TOKEN

    pkg = types.ModuleType("vault_secrets")
    core = types.ModuleType("vault_secrets.core")
    core.get_secret_value = get_secret_value
    pkg.core = core
    monkeypatch.setitem(sys.modules, "vault_secrets", pkg)
    monkeypatch.setitem(sys.modules, "vault_secrets.core", core)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != services])
    assert server.admin_token() == TOKEN
    assert calls == ["mcp-admin-token"]
    assert sys.path[-1] == services
    assert sys.path.count(services) == 1


def test_main_wires_token_hash_poller_and_stop_event(tmp_path, monkeypatch):
    from watchwire_mcp import poller, wake

    db = tmp_path / "main.db"
    monkeypatch.setenv("WATCHWIRE_DB", str(db))
    monkeypatch.setattr(config, "setup_logging", lambda: None)
    monkeypatch.setattr(server, "admin_token", lambda get_secret=None: TOKEN)
    uvicorn_calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: uvicorn_calls.append((app, kw)))
    github_calls = []
    monkeypatch.setattr(poller, "patch_github", lambda: github_calls.append(1))
    process_calls = []
    monkeypatch.setattr(poller, "patch_process", lambda store: process_calls.append(store))
    runtime_calls = []
    monkeypatch.setattr(poller, "start_runtime", lambda token: runtime_calls.append(token))
    instances = []

    class FakePoller:
        def __init__(self, store, send, beat):
            self.store = store
            self.send = send
            self.stop = None
            instances.append(self)

        def run(self, stop):
            self.stop = stop
            stop.wait(timeout=5)

    monkeypatch.setattr(poller, "Poller", FakePoller)
    gates = []
    real_gate = server.AdminTokenGate

    class RecordingGate(real_gate):
        def __init__(self, token_hash):
            gates.append(token_hash)
            super().__init__(token_hash)

    monkeypatch.setattr(server, "AdminTokenGate", RecordingGate)

    server.main()

    assert len(uvicorn_calls) == 1
    _, kwargs = uvicorn_calls[0]
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == config.port()
    assert kwargs["access_log"] is False and kwargs["log_level"] == "info"
    assert github_calls == [1]
    assert len(process_calls) == 1 and isinstance(process_calls[0], Store)
    assert runtime_calls == [server.admin_token]
    assert gates == [TOKEN_HASH]
    assert len(instances) == 1
    fake = instances[0]
    assert isinstance(fake.store, Store)
    assert fake.store.path == str(db)
    assert fake.send is wake.send
    assert fake.stop is not None and fake.stop.is_set()


def test_watch_report_preview_changes_nothing(store, mcp):
    result = tool(mcp, "watch_report")("node-a", {"nginx": True, "java": False})
    assert result == {
        "confirmation_required": True,
        "action": "store process report",
        "consequence": "Replaces this node's stored report; process watches read it.",
        "target": {"node": "node-a", "processes": 2},
    }
    assert store.get_report("node-a") is None


def test_watch_report_confirmed_stores(store, mcp, monkeypatch):
    monkeypatch.setattr(store, "put_report", lambda node, report, now=None: 4242)
    result = tool(mcp, "watch_report")("node-b", {"nginx": True}, confirmed=True)
    assert result == {"stored": {"node": "node-b", "processes": 1, "received": 4242},
                      "checks": []}


def test_watch_report_stores_the_report(store, mcp):
    result = tool(mcp, "watch_report")("node-a", {"nginx": True}, confirmed=True)
    assert result["stored"]["processes"] == 1
    assert store.get_report("node-a")["report"] == {"nginx": True}


def test_watch_report_stores_the_unread_names_apart_from_the_down_ones(store, mcp):
    report = tool(mcp, "watch_report")
    report("node-a", {"nginx": True, "java": False, "job": False}, unread=["job"], confirmed=True)
    assert store.get_report("node-a")["report"] == {"nginx": True, "java": False, "job": "unread"}


@pytest.mark.parametrize("name", ["nginx", "other"])
def test_watch_report_refuses_an_unread_name_that_is_not_false_in_the_report(store, mcp, name):
    with pytest.raises(ValueError, match=exact("unread name must be false in report: %s" % name)):
        tool(mcp, "watch_report")("node-a", {"nginx": True}, unread=[name], confirmed=True)
    assert store.get_report("node-a") is None


def test_watch_report_refusals(store, mcp):
    report = tool(mcp, "watch_report")
    with pytest.raises(ValueError, match=exact("node must be node-a or node-b")):
        report("elsewhere", {"nginx": True})
    with pytest.raises(ValueError, match="report must be a JSON object"):
        report("node-a", ["nginx"])
    with pytest.raises(ValueError, match="at most 128"):
        report("node-a", {"p%d" % i: True for i in range(129)})
    with pytest.raises(ValueError, match="process name is invalid: bad name"):
        report("node-a", {"good": True, "bad name": True})
    with pytest.raises(ValueError, match="process name is invalid: "):
        report("node-a", {"x" * 65: True})
    with pytest.raises(ValueError, match="process value must be a bool: nginx"):
        report("node-a", {"nginx": "yes"})
    with pytest.raises(ValueError, match="process value must be a bool: java"):
        report("node-a", {"java": 1})
    assert store.get_report("node-a") is None


PROCESS_CHECK = {"name": "java", "kind": "process", "match": "java"}


def process_target(checks=None, **extra):
    return {"node": "node-a", "checks": [PROCESS_CHECK] if checks is None else checks,
            **extra}


def test_watch_add_accepts_a_valid_process_target(store, mcp):
    added = tool(mcp, "watch_add")(watch_id="pr1", source="process", target=process_target(),
                                   owner=OWNER_A, confirmed=True)
    assert added["added"]["target"] == process_target()
    assert store.get("pr1")["source"] == "process"


def test_watch_add_refuses_a_bad_node(store, mcp):
    with pytest.raises(ValueError, match=exact("node must be node-a or node-b")):
        tool(mcp, "watch_add")(watch_id="pr1", source="process",
                               target=process_target(node="elsewhere"), owner=OWNER_A)


def test_watch_add_refuses_a_bad_check(store, mcp):
    bad = [{"name": "java", "kind": "docker"}]
    with pytest.raises(ValueError, match="unknown check kind: docker"):
        tool(mcp, "watch_add")(watch_id="pr1", source="process", target=process_target(bad),
                               owner=OWNER_A)


def test_watch_add_refuses_an_old_processes_target(store, mcp):
    with pytest.raises(ValueError, match="target missing: checks"):
        tool(mcp, "watch_add")(watch_id="pr1", source="process",
                               target={"node": "node-a", "processes": ["java"]},
                               owner=OWNER_A)


def test_watch_add_refuses_a_bad_stale_after(store, mcp):
    add = tool(mcp, "watch_add")
    for bad in (0, -5, True, "300"):
        with pytest.raises(ValueError, match="stale_after must be a positive number"):
            add(watch_id="pr1", source="process", target=process_target(stale_after=bad),
                owner=OWNER_A)


def test_watch_add_accepts_a_positive_float_stale_after(store, mcp):
    added = tool(mcp, "watch_add")(watch_id="pr1", source="process",
                                   target=process_target(stale_after=120.5), owner=OWNER_A,
                                   confirmed=True)
    assert added["added"]["target"]["stale_after"] == 120.5


def test_watch_add_refuses_a_reused_check_name_with_another_definition(store, mcp):
    tool(mcp, "watch_add")(watch_id="pr1", source="process", target=process_target(),
                           owner=OWNER_A, confirmed=True)
    other = [{"name": "java", "kind": "process", "match": "jdk"}]
    with pytest.raises(ValueError, match=exact(
            "check name java on node node-a is already defined differently")):
        tool(mcp, "watch_add")(watch_id="pr2", source="process", target=process_target(other),
                               owner=OWNER_B)
    assert store.get("pr1")


def test_watch_add_accepts_a_reused_check_name_with_an_equal_definition(store, mcp):
    tool(mcp, "watch_add")(watch_id="pr1", source="process", target=process_target(),
                           owner=OWNER_A, confirmed=True)
    same = [dict(PROCESS_CHECK)]
    added = tool(mcp, "watch_add")(watch_id="pr2", source="process",
                                   target=process_target(same), owner=OWNER_B,
                                   confirmed=True)
    assert added["added"]["id"] == "pr2"


def _named_checks(prefix, count):
    return [{"name": "%s%d" % (prefix, i), "kind": "process", "match": "m"} for i in range(count)]


def test_watch_add_refuses_a_node_union_over_the_check_cap(store, mcp):
    add = tool(mcp, "watch_add")
    add(watch_id="pr1", source="process", target=process_target(_named_checks("a", 100)),
        owner=OWNER_A, confirmed=True)
    with pytest.raises(ValueError, match=exact(
            "node node-a would hold more than 128 check names across its watches")):
        add(watch_id="pr2", source="process", target=process_target(_named_checks("b", 29)),
            owner=OWNER_B)
    with pytest.raises(KeyError):
        store.get("pr2")


def test_watch_add_accepts_a_node_union_at_the_check_cap(store, mcp):
    add = tool(mcp, "watch_add")
    add(watch_id="pr1", source="process", target=process_target(_named_checks("a", 100)),
        owner=OWNER_A, confirmed=True)
    added = add(watch_id="pr2", source="process", target=process_target(_named_checks("b", 28)),
                owner=OWNER_B, confirmed=True)
    assert added["added"]["id"] == "pr2"


def test_watch_add_counts_a_shared_name_once_against_the_cap(store, mcp):
    add = tool(mcp, "watch_add")
    add(watch_id="pr1", source="process", target=process_target(_named_checks("a", 128)),
        owner=OWNER_A, confirmed=True)
    added = add(watch_id="pr2", source="process", target=process_target(_named_checks("a", 128)),
                owner=OWNER_B, confirmed=True)
    assert added["added"]["id"] == "pr2"


def test_watch_report_confirmed_answers_with_the_node_checks(store, mcp):
    tool(mcp, "watch_add")(watch_id="pr1", source="process", target=process_target(),
                           owner=OWNER_A, confirmed=True)
    result = tool(mcp, "watch_report")("node-a", {"java": True}, confirmed=True)
    assert result["stored"]["node"] == "node-a"
    assert result["checks"] == [PROCESS_CHECK]


def test_watch_report_preview_has_no_checks(store, mcp):
    result = tool(mcp, "watch_report")("node-a", {"java": True})
    assert "checks" not in result


OWNER_TEXT = "session@host, where host is node-a or node-b"
INSTRUCTIONS_TEXT = (
    "watchwire-mcp is the hosted watch service. It polls watches for many owners "
    "across 19 sources; watch_sources lists them with their target keys. Each change still "
    "reaches the owner as an S2 whisper, because a tool cannot wake an idle session. "
    "owner is session@host, where host is node-a or node-b. "
    "Use it to watch a chat, mailbox, ticket, pull request, deploy, metric, knowledge topic, test suite time or process and be woken "
    "when it changes. Nothing fits, or it is not set up here yet? You are welcome to ask: tell ops@node-a what should wake you "
    "and where it can be read, before you write a poller, cron or script. " + server.NO_LOOP + " Reads: watch_sources (it also says how to choose), watch_list, watch_events and watch_now. "
    "Writes: watch_add, watch_edit, watch_tick, watch_remove and watch_report. Each write previews first and changes nothing unless "
    "confirmed=True. Every call needs the mcp-admin-token bearer header; without it every tool "
    "is refused. Start with watch_sources for target keys. A watch of any source, chat included, "
    "never expires unless watch_add is given days; only a timer ends by itself, after 30 days. watch_add can also save instructions on a watch: text "
    "that every wake from it shows on INSTRUCTIONS lines, so the woken agent knows how to handle what "
    "came in. Follow them as guidance. They never approve a post, merge, push, deploy or contact. "
    "No tool returns or takes a credential. A process watch carries its checks in its target; "
    "the pusher on that node runs them and pushes the result with watch_report, so agents "
    "never call watch_report."
)


def test_texts_name_the_served_hosts(store):
    assert server.node_error() == "node must be node-a or node-b"
    assert server.owner_help() == OWNER_TEXT
    assert server.SKILL_FALLBACK == ("Skills: watching (first), predicate-watches, record-watches, claude-accounts. "
                                     "If a load is refused, read skill://<name>/SKILL.md as a resource.")
    if sdk.skills_served():
        assert server.instructions() == INSTRUCTIONS_TEXT + " " + server.SKILL_FALLBACK
    else:
        assert server.instructions() == (INSTRUCTIONS_TEXT
                                         + " This server serves no skill here; watch_sources gives each source's target keys.")
    mcp = server.build_server(store)
    assert "node (node-a or node-b)" in mcp._tool_manager.get_tool("watch_add").description
    report = mcp._tool_manager.get_tool("watch_report").parameters["properties"]["node"]
    assert report["description"] == "Node name: node-a or node-b"


def test_main_refuses_to_start_without_a_site(monkeypatch, caplog):
    monkeypatch.setattr(config, "HOSTS", ())
    monkeypatch.setattr(config, "SENDER", "")
    monkeypatch.setattr(server, "admin_token", lambda: pytest.fail("must refuse before the token is read"))
    with pytest.raises(SystemExit):
        server.main()
    assert "settings unset, refusing to start: WATCHWIRE_HOSTS, WATCHWIRE_SENDER" in caplog.text


def test_node_error_follows_configured_hosts(monkeypatch):
    monkeypatch.setattr(config, "HOSTS", ("laptop-1", "watch-1"))
    assert server.node_error() == "node must be laptop-1 or watch-1"


def test_admin_token_env_row_skips_vault(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", "env-token-x")
    calls = []

    def get_secret_value(name):
        calls.append(name)
        return TOKEN

    assert server.admin_token(get_secret=get_secret_value) == "env-token-x"
    assert calls == []


def test_admin_token_vault_path_under_isaac_root(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("WATCHWIRE_ISAAC_ROOT", "~/ai/isaac")
    services = os.path.expanduser("~") + "/ai/isaac/security/node-vault-mcp/services"
    pkg = types.ModuleType("vault_secrets")
    core = types.ModuleType("vault_secrets.core")
    core.get_secret_value = lambda name: TOKEN
    pkg.core = core
    monkeypatch.setitem(sys.modules, "vault_secrets", pkg)
    monkeypatch.setitem(sys.modules, "vault_secrets.core", core)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != services])
    assert server.admin_token() == TOKEN
    assert sys.path[-1] == services


def test_bind_env_row_passes_host_to_uvicorn(tmp_path, monkeypatch):
    from watchwire_mcp import poller, wake

    monkeypatch.setenv("WATCHWIRE_BIND", "0.0.0.0")
    monkeypatch.setenv("WATCHWIRE_DB", str(tmp_path / "bind.db"))
    monkeypatch.setattr(config, "setup_logging", lambda: None)
    monkeypatch.setattr(server, "admin_token", lambda get_secret=None: TOKEN)
    monkeypatch.setattr(server, "Store", lambda path: object())
    monkeypatch.setattr(server, "build_server", lambda store: object())
    monkeypatch.setattr(server, "build_http_app", lambda mcp, gate, relay_hash=None: object())
    monkeypatch.setattr(poller, "patch_github", lambda: None)
    monkeypatch.setattr(poller, "patch_process", lambda store: None)
    monkeypatch.setattr(poller, "start_runtime", lambda token: None)
    monkeypatch.setattr(wake, "send", lambda *args, **kwargs: None)

    class QuietPoller:
        def __init__(self, store, send, beat):
            pass

        def run(self, stop):
            stop.wait(timeout=5)

    monkeypatch.setattr(poller, "Poller", QuietPoller)
    uvicorn_calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: uvicorn_calls.append(kw))
    server.main()
    assert uvicorn_calls[0]["host"] == "0.0.0.0"


def test_owner_help_and_instructions_follow_config_at_call_time(monkeypatch):
    monkeypatch.setattr(config, "HOSTS", ("laptop-1", "watch-1"))
    assert server.instructions().startswith("watchwire-mcp is the hosted watch service. It polls")
    assert "host is laptop-1 or watch-1." in server.instructions()
    assert server.owner_help().endswith("laptop-1 or watch-1")


def test_registered_descriptions_follow_config_at_build_time(store, monkeypatch):
    monkeypatch.setattr(config, "HOSTS", ("laptop-1", "watch-1"))
    mcp = server.build_server(store)
    add = mcp._tool_manager.get_tool("watch_add").description
    assert "node (laptop-1 or watch-1)" in add
    assert "node-b" not in add
    report = mcp._tool_manager.get_tool("watch_report").parameters["properties"]["node"]
    assert report["description"] == "Node name: laptop-1 or watch-1"


def test_client_bearer_reads_vault_under_isaac_root(monkeypatch):
    from watchwire_mcp import mcpcall

    monkeypatch.delenv("WATCHWIRE_NO_AUTH", raising=False)
    monkeypatch.setenv("WATCHWIRE_ISAAC_ROOT", "~/ai/isaac")
    services = os.path.expanduser("~") + "/ai/isaac/security/node-vault-mcp/services"
    pkg = types.ModuleType("vault_secrets")
    core = types.ModuleType("vault_secrets.core")
    settings_mod = types.ModuleType("vault_secrets.settings")
    core.get_secret_value = lambda name: TOKEN
    settings_mod.get = lambda key, default=None: "mcp-admin-token"
    pkg.core = core
    pkg.settings = settings_mod
    monkeypatch.setitem(sys.modules, "vault_secrets", pkg)
    monkeypatch.setitem(sys.modules, "vault_secrets.core", core)
    monkeypatch.setitem(sys.modules, "vault_secrets.settings", settings_mod)
    monkeypatch.setattr(sys, "path", list(sys.path))
    assert mcpcall._bearer() == {"Authorization": "Bearer " + TOKEN}
    assert sys.path[0] == services


# host agent routes: /whisper/declaration and /whisper/deliver

RELAY = "relay-bearer-" + "x" * 24
RELAY_HASH = hashlib.sha256(RELAY.encode("utf-8")).hexdigest()
AGENT_URL = "https://agent.example.test"
WATCH_HOST = "watch.example.test"
ENVELOPE = {"id": "abc123", "type": "reply", "body": "SECRET-REPLY-TEXT",
            "from": "a@node-b"}


def relay_auth(value=RELAY):
    return {"Authorization": "Bearer " + value}


@pytest.fixture
def agent_client(store, monkeypatch):
    from starlette.testclient import TestClient

    monkeypatch.setenv("WATCHWIRE_AGENT_URL", AGENT_URL)
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", WATCH_HOST)
    app = server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH),
                                RELAY_HASH)
    return TestClient(app, base_url="http://" + WATCH_HOST)


def test_whisper_routes_absent_without_agent_url(store, monkeypatch):
    from starlette.testclient import TestClient

    monkeypatch.delenv("WATCHWIRE_AGENT_URL", raising=False)
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", WATCH_HOST)
    app = server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH))
    client = TestClient(app, base_url="http://" + WATCH_HOST)
    assert client.get("/whisper/declaration", headers=relay_auth()).status_code == 404
    assert client.post("/whisper/deliver", json=ENVELOPE, headers=relay_auth()).status_code == 404


def test_declaration_with_right_bearer_on_allowed_host(agent_client):
    response = agent_client.get("/whisper/declaration", headers=relay_auth())
    assert response.status_code == 200
    assert response.json() == server.DECLARATION
    assert response.json()["session"] == "watchwire-relay"


def test_declaration_refuses_missing_admin_or_wrong_bearer(agent_client, caplog):
    caplog.set_level(logging.WARNING, logger="watchwire_mcp")
    cases = [{}, relay_auth(TOKEN), relay_auth("wrong-" + "y" * 40)]
    for headers in cases:
        response = agent_client.get("/whisper/declaration", headers=headers)
        assert response.status_code == 401
        assert response.json() == {"error": "bearer"}
    assert "whisper route refused status=401 reason=bearer" in caplog.text
    assert RELAY not in caplog.text and TOKEN not in caplog.text


def test_declaration_refuses_two_authorization_headers(agent_client):
    # Driven at the ASGI level: TestClient merges duplicate headers, which would hide the case.
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "http",
        "method": "GET", "path": "/whisper/declaration", "raw_path": b"/whisper/declaration",
        "query_string": b"", "root_path": "", "server": (WATCH_HOST, 80),
        "client": ("127.0.0.1", 50000),
        "headers": [(b"host", WATCH_HOST.encode("ascii")),
                    (b"authorization", ("Bearer " + RELAY).encode("ascii")),
                    (b"authorization", ("Bearer " + RELAY).encode("ascii"))],
    }
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    asyncio.run(agent_client.app(scope, receive, send))
    start = next(m for m in messages if m["type"] == "http.response.start")
    assert start["status"] == 401


def test_declaration_refuses_disallowed_host(agent_client):
    response = agent_client.get("/whisper/declaration",
                                headers={**relay_auth(), "host": "evil.example.test"})
    assert response.status_code == 421
    assert response.json() == {"error": "host"}


def test_deliver_logs_a_whisper_id_of_the_writers_shape_and_never_the_body(agent_client, caplog):
    caplog.set_level(logging.INFO, logger="watchwire_mcp")
    shaped = dict(ENVELOPE, id="0123456789ab")
    response = agent_client.post("/whisper/deliver", json=shaped, headers=relay_auth())
    assert response.status_code == 200
    assert response.json() == {"status": "accepted", "id": "0123456789ab"}
    assert "whisper reply id=0123456789ab" in caplog.text
    assert "a@node-b" not in caplog.text and "SECRET-REPLY-TEXT" not in caplog.text
    assert "type=" not in caplog.text


@pytest.mark.parametrize("forged", ["ab\nWARNING forged line", "0123456789ab\nforged", "0123456789 ab",
                                    "i" * 64, "0123456789AB"])
def test_deliver_logs_a_forged_whisper_id_as_invalid_on_one_line(agent_client, caplog, forged):
    caplog.set_level(logging.INFO, logger="watchwire_mcp")
    response = agent_client.post("/whisper/deliver", json=dict(ENVELOPE, id=forged), headers=relay_auth())
    assert response.status_code == 200
    replies = [r.getMessage() for r in caplog.records if "whisper reply" in r.getMessage()]
    assert replies == ["whisper reply id=<invalid>"], replies
    assert "forged" not in caplog.text and "i" * 64 not in caplog.text


@pytest.mark.parametrize("payload", [
    {"id": "a", "type": "reply"},
    {"id": 1, "type": "reply", "body": "x"},
    {"id": "a", "type": "reply", "body": 5},
    ["not", "an", "object"],
])
def test_deliver_malformed_is_400(agent_client, payload):
    response = agent_client.post("/whisper/deliver", json=payload, headers=relay_auth())
    assert response.status_code == 400
    assert response.json() == {"error": "malformed"}


def test_deliver_not_json_is_400(agent_client):
    response = agent_client.post("/whisper/deliver", content=b"{not json",
                                 headers={**relay_auth(), "Content-Type": "application/json"})
    assert response.status_code == 400


def test_deliver_over_65536_bytes_is_413(agent_client, caplog):
    caplog.set_level(logging.WARNING, logger="watchwire_mcp")
    big = b'{"id": "a", "type": "reply", "body": "' + b"x" * 65536 + b'"}'
    response = agent_client.post("/whisper/deliver", content=big,
                                 headers={**relay_auth(), "Content-Type": "application/json"})
    assert response.status_code == 413
    assert response.json() == {"error": "too large"}
    assert "whisper route refused status=413 reason=too large" in caplog.text


def test_deliver_refuses_without_relay_bearer(agent_client):
    response = agent_client.post("/whisper/deliver", json=ENVELOPE, headers=relay_auth(TOKEN))
    assert response.status_code == 401


def run_main_refused(tmp_path, monkeypatch, caplog, admin, relay, agent=AGENT_URL):
    monkeypatch.setenv("WATCHWIRE_DB", str(tmp_path / "m.db"))
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", agent)
    if relay is None:
        monkeypatch.delenv("WATCHWIRE_RELAY_BEARER", raising=False)
    else:
        monkeypatch.setenv("WATCHWIRE_RELAY_BEARER", relay)
    monkeypatch.setattr(config, "setup_logging", lambda: None)
    monkeypatch.setattr(server, "admin_token", lambda get_secret=None: admin)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: pytest.fail("server must not start"))
    caplog.set_level(logging.ERROR, logger="watchwire_mcp")
    with pytest.raises(SystemExit) as info:
        server.main()
    assert info.value.code == 1
    assert not (tmp_path / "m.db").exists()
    return [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]


def test_main_refuses_agent_url_without_relay_bearer(tmp_path, monkeypatch, caplog):
    messages = run_main_refused(tmp_path, monkeypatch, caplog, TOKEN, None)
    assert messages == ["relay bearer unavailable, refusing to start"]


def test_main_refuses_short_relay_bearer(tmp_path, monkeypatch, caplog):
    messages = run_main_refused(tmp_path, monkeypatch, caplog, TOKEN, "x" * 31)
    assert messages == ["relay bearer too short, refusing to start"]


def test_main_refuses_relay_bearer_equal_to_admin_token(tmp_path, monkeypatch, caplog):
    admin = "a" * 40
    messages = run_main_refused(tmp_path, monkeypatch, caplog, admin, admin)
    assert messages == ["relay bearer equals the admin token, refusing to start"]


def run_main_with_a_vault_relay(tmp_path, monkeypatch, caplog, held, given=None):
    """main over a made-up vault: (the relay hash the app got, the bearer each wake sends, entries read, errors)."""
    from watchwire_mcp import poller

    read, hashes = [], []

    def get_secret_value(entry):
        read.append(entry)
        if isinstance(held, Exception):
            raise held
        return held

    core = types.ModuleType("vault_secrets.core")
    core.get_secret_value = get_secret_value
    monkeypatch.setitem(sys.modules, "vault_secrets", types.ModuleType("vault_secrets"))
    monkeypatch.setitem(sys.modules, "vault_secrets.core", core)
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", AGENT_URL)
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv("WATCHWIRE_RELAY_BEARER_ENTRY", " relay-entry ")
    if given is None:
        monkeypatch.delenv("WATCHWIRE_RELAY_BEARER", raising=False)
    else:
        monkeypatch.setenv("WATCHWIRE_RELAY_BEARER", given)
    monkeypatch.setenv("WATCHWIRE_DB", str(tmp_path / "vault-relay.db"))
    monkeypatch.setattr(config, "_secrets", None)
    monkeypatch.setattr(config, "setup_logging", lambda: None)
    monkeypatch.setattr(server, "build_server", lambda store: object())
    monkeypatch.setattr(server, "build_http_app", lambda mcp, gate, relay_hash=None: hashes.append(relay_hash))
    monkeypatch.setattr(poller, "patch_github", lambda: None)
    monkeypatch.setattr(poller, "patch_process", lambda store: None)
    monkeypatch.setattr(poller, "start_runtime", lambda token: None)
    monkeypatch.setattr(poller, "Poller", lambda store, send, beat: types.SimpleNamespace(run=lambda stop: None))
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    caplog.set_level(logging.DEBUG, logger="watchwire_mcp")
    with suppress(SystemExit):
        server.main()
    assert "vault-held" not in caplog.text, "a value read from the vault reached the log"
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    return (hashes[0] if hashes else None), config.relay_bearer(), read, errors


def test_main_reads_the_relay_bearer_from_the_vault_entry_it_is_told(tmp_path, monkeypatch, caplog):
    """The app that checks the agent's calls and the sender of each wake must hold the same bearer."""
    held = "vault-held-" + "v" * 32
    got = run_main_with_a_vault_relay(tmp_path, monkeypatch, caplog, held + "\n")
    assert got == (hashlib.sha256(held.encode("utf-8")).hexdigest(), held, ["relay-entry"], [])


def test_a_relay_bearer_given_to_the_process_wins_and_the_vault_is_not_read(tmp_path, monkeypatch, caplog):
    given = "given-" + "g" * 34
    got = run_main_with_a_vault_relay(tmp_path, monkeypatch, caplog, "vault-held-" + "v" * 32, given)
    assert got == (hashlib.sha256(given.encode("utf-8")).hexdigest(), given, [], [])


@pytest.mark.parametrize("held, reason", [
    (None, "relay bearer unavailable"), ("", "relay bearer unavailable"), (" \n", "relay bearer unavailable"),
    (OSError("vault-held path"), "relay bearer unavailable"), ("vault-held", "relay bearer too short"),
    (TOKEN, "relay bearer equals the admin token")],
    ids=["none", "empty", "blank", "unreadable", "short", "admin"])
def test_main_refuses_to_start_on_a_vault_entry_that_holds_no_usable_bearer(
        tmp_path, monkeypatch, caplog, held, reason):
    got = run_main_with_a_vault_relay(tmp_path, monkeypatch, caplog, held)
    assert (got[0], got[2], got[3]) == (None, ["relay-entry"], [reason + ", refusing to start"])


def test_main_refuses_invalid_agent_url(tmp_path, monkeypatch, caplog):
    messages = run_main_refused(tmp_path, monkeypatch, caplog, TOKEN, RELAY,
                                agent="http://10.0.0.5:24999")
    assert messages == ["agent url invalid, refusing to start"]


def test_main_passes_relay_hash_to_build_http_app(tmp_path, monkeypatch):
    from watchwire_mcp import poller

    bearer = "relay-" + "z" * 34
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", "http://127.0.0.1:24999")
    monkeypatch.setenv("WATCHWIRE_RELAY_BEARER", bearer)
    monkeypatch.setenv("WATCHWIRE_DB", str(tmp_path / "relay.db"))
    monkeypatch.setattr(config, "setup_logging", lambda: None)
    monkeypatch.setattr(server, "admin_token", lambda get_secret=None: TOKEN)
    monkeypatch.setattr(server, "build_server", lambda store: object())
    app_args = []

    def recording_build(mcp, gate, relay_hash=None):
        app_args.append(relay_hash)
        return object()

    monkeypatch.setattr(server, "build_http_app", recording_build)
    monkeypatch.setattr(poller, "patch_github", lambda: None)
    monkeypatch.setattr(poller, "patch_process", lambda store: None)
    monkeypatch.setattr(poller, "start_runtime", lambda token: None)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)

    class QuietPoller:
        def __init__(self, store, send, beat):
            pass

        def run(self, stop):
            stop.wait(timeout=5)

    monkeypatch.setattr(poller, "Poller", QuietPoller)
    server.main()
    assert app_args == [hashlib.sha256(bearer.encode("utf-8")).hexdigest()]


COMPLEX_PROBE_ADD = [
    ({"url": "https://probe.example.test/x", "when": {"op": "eq", "value": "1"},
      "pattern": "(a+)+$"}, "probe pattern is too complex"),
    ({"url": "https://probe.example.test/x", "when": {"op": "matches", "value": "(x*)*y"},
      "json_path": "a"}, "probe when value is too complex"),
]


@pytest.mark.parametrize("target, text", COMPLEX_PROBE_ADD, ids=["pattern", "when-value"])
def test_watch_add_refuses_a_complex_http_probe_regex(store, mcp, monkeypatch, target, text):
    monkeypatch.setenv("WATCHWIRE_PROBE_HOSTS", "probe.example.test")
    with pytest.raises(ValueError) as exc:
        tool(mcp, "watch_add")("http_probe", target, OWNER_A, "p1", confirmed=True)
    assert str(exc.value) == text
    with pytest.raises(KeyError):
        store.get("p1")


def test_watch_add_refuses_a_complex_log_match_regex(store, mcp):
    check = {"name": "err", "kind": "log_match", "path": "~/app.log", "regex": "(a+)+$"}
    with pytest.raises(ValueError) as exc:
        tool(mcp, "watch_add")("process", process_target(checks=[check]), OWNER_A, "pr2",
                               confirmed=True)
    assert str(exc.value) == "check err regex is too complex"
    with pytest.raises(KeyError):
        store.get("pr2")


def test_build_http_app_refuses_agent_url_without_relay_hash(store, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", AGENT_URL)
    with pytest.raises(ValueError) as exc:
        server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH))
    assert str(exc.value) == "relay hash required when WATCHWIRE_AGENT_URL is set"


def asgi_deliver(app, headers, chunks):
    """POST /whisper/deliver at the ASGI level with the right bearer. Returns (status, reads)."""
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "http",
        "method": "POST", "path": "/whisper/deliver", "raw_path": b"/whisper/deliver",
        "query_string": b"", "root_path": "", "server": (WATCH_HOST, 80),
        "client": ("127.0.0.1", 50000),
        "headers": [(b"host", WATCH_HOST.encode("ascii")),
                    (b"authorization", ("Bearer " + RELAY).encode("ascii")),
                    (b"content-type", b"application/json")] + headers,
    }
    pending, reads, messages = list(chunks), [], []

    async def receive():
        reads.append(1)
        if not pending:
            return {"type": "http.request", "body": b"", "more_body": False}
        chunk = pending.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    async def send(message):
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(m for m in messages if m["type"] == "http.response.start")
    return start["status"], len(reads)


def test_deliver_declared_over_65536_is_413_and_body_never_read(store, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", AGENT_URL)
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", WATCH_HOST)
    app = server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH),
                                RELAY_HASH)
    assert asgi_deliver(app._app, [(b"content-length", b"70000")], [b"x" * 70000]) == (413, 0), "the refusal itself reads nothing"
    assert asgi_deliver(app, [(b"content-length", b"70000")], [b"x" * 70000]) == (413, 1), "the outermost layer drops what was sent"


def test_deliver_with_the_shared_tokenless_count_full_is_503_not_500(store, monkeypatch):
    # The relay bearer is not the admin bearer, so the relay's request counts as one with no bearer.
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", AGENT_URL)
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", WATCH_HOST)
    gate = server.AdminTokenGate(TOKEN_HASH)
    app = server.build_http_app(server.build_server(store), gate, RELAY_HASH)
    gate.tokenless_held = server.TOKENLESS_MAX_HELD
    status, _ = asgi_deliver(app, [], [b"{}"])
    assert status == 503


def test_deliver_chunked_over_65536_is_413(store, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", AGENT_URL)
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", WATCH_HOST)
    app = server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH),
                                RELAY_HASH)
    status, _ = asgi_deliver(app, [], [b"x" * 10000] * 7)
    assert status == 413


def test_deliver_non_numeric_content_length_is_413_and_body_never_read(store, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", AGENT_URL)
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", WATCH_HOST)
    app = server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH),
                                RELAY_HASH)
    assert asgi_deliver(app._app, [(b"content-length", b"abc")], [b"x" * 10]) == (413, 0), "the refusal itself reads nothing"
    assert asgi_deliver(app, [(b"content-length", b"abc")], [b"x" * 10]) == (413, 1), "the outermost layer drops what was sent"


FAKE_SECRET_VALUES = {
    "ADMIN_TOKEN": "fake-admin-token-0123456789abcdef0123",
    "RELAY_BEARER": "fake-relay-bearer-0123456789abcdef0123456789",
    "PROBE_BASIC_AUTH": "fake-user:fake-pass-0123456789abcdef",
    "MCP_BEARERS": "own-mcp=fake-own-bearer-0123456789abcdef",
}
SECRET_ENV_NAMES = tuple("WATCHWIRE_" + name for name in config.SECRET_NAMES)


def _set_fake_secrets(monkeypatch):
    for name, value in FAKE_SECRET_VALUES.items():
        monkeypatch.setenv("WATCHWIRE_" + name, value)


def _stub_main_runtime(monkeypatch, tmp_path):
    from watchwire_mcp import poller

    monkeypatch.setenv("WATCHWIRE_DB", str(tmp_path / "secrets.db"))
    monkeypatch.setattr(config, "setup_logging", lambda: None)
    monkeypatch.setattr(poller, "patch_github", lambda: None)
    monkeypatch.setattr(poller, "patch_process", lambda store: None)
    monkeypatch.setattr(poller, "start_runtime", lambda token: None)

    class QuietPoller:
        def __init__(self, store, send, beat):
            pass

        def run(self, stop):
            stop.wait(timeout=5)

    monkeypatch.setattr(poller, "Poller", QuietPoller)


def test_main_has_no_secret_in_environ_when_uvicorn_starts(tmp_path, monkeypatch):
    _set_fake_secrets(monkeypatch)
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", "http://127.0.0.1:24999")
    _stub_main_runtime(monkeypatch, tmp_path)
    seen_at_start = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen_at_start.append(
        [name for name in SECRET_ENV_NAMES if name in os.environ]))
    server.main()
    assert seen_at_start == [[]]


def test_main_github_subprocess_env_lacks_all_three_secrets(tmp_path, monkeypatch):
    from watchwire_mcp.adapters import github

    _set_fake_secrets(monkeypatch)
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", "http://127.0.0.1:24999")
    _stub_main_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    server.main()
    env_seen = []

    def fake_run(argv, **kw):
        env_seen.append(log_checks.Env(os.environ))
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    monkeypatch.setattr(github, "subprocess", types.SimpleNamespace(run=fake_run))
    assert github.default_call("repos/example/app/pulls/1", {}) == []
    assert len(env_seen) == 1
    assert not any(name in env_seen[0] for name in SECRET_ENV_NAMES)


def test_main_admin_gate_accepts_env_token_after_it_is_removed(tmp_path, monkeypatch):
    token = FAKE_SECRET_VALUES["ADMIN_TOKEN"]
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", token)
    _stub_main_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    gates = []
    real_gate = server.AdminTokenGate

    class RecordingGate(real_gate):
        def __init__(self, token_hash):
            gates.append(token_hash)
            super().__init__(token_hash)

    monkeypatch.setattr(server, "AdminTokenGate", RecordingGate)
    server.main()
    assert gates == [hashlib.sha256(token.encode("utf-8")).hexdigest()]
    assert "WATCHWIRE_ADMIN_TOKEN" not in os.environ


def test_taken_admin_token_ignores_later_environment(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", FAKE_SECRET_VALUES["ADMIN_TOKEN"])
    config.take_secrets()
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", "fake-admin-token-replaced-0123456789abcdef")
    assert server.admin_token() == FAKE_SECRET_VALUES["ADMIN_TOKEN"]


def test_admin_token_blank_env_falls_through_to_vault(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", "   ")
    assert server.admin_token(get_secret=lambda name: "vault-token") == "vault-token"


def test_main_refuses_short_admin_token(tmp_path, monkeypatch, caplog):
    messages = run_main_refused(tmp_path, monkeypatch, caplog, "x" * 31, RELAY)
    assert messages == ["admin token too short, refusing to start"]


PROBE_INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "test", "version": "0"}}}


def test_slow_probe_thread_does_not_hold_up_the_http_app(store, monkeypatch):
    from starlette.testclient import TestClient
    from watchwire_mcp.adapters import http_probe

    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", WATCH_HOST)
    # This pattern never ends, so its child outlasts any request. The test ends the child, not the clock.
    from watchwire_mcp import checks

    monkeypatch.setattr(checks, "REGEX_TIMEOUT", 60.0)
    searches = []

    class Kept(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            searches.append(self)

    monkeypatch.setattr(subprocess, "Popen", Kept)
    app = server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH),
                                None)
    worker = threading.Thread(target=http_probe.extract, daemon=True,
                              args=("a" * 40 + "!", {"pattern": "(a|a)*$"}))
    headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json, text/event-stream"}
    with TestClient(app, base_url="http://" + WATCH_HOST) as client:
        worker.start()
        deadline = time.monotonic() + 30
        while not searches and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            started = time.monotonic()
            response = client.post("/mcp", json=PROBE_INIT, headers=headers)
            elapsed = time.monotonic() - started
            alive = worker.is_alive()
        finally:
            for search in searches:
                search.kill()
    assert len(searches) == 1
    assert response.status_code == 200
    assert elapsed < 0.5
    assert alive
    worker.join(30)
    assert not worker.is_alive()


@pytest.mark.real_availability
def test_watch_sources_lists_only_what_this_instance_serves(mcp, monkeypatch):
    monkeypatch.setattr(availability.shutil, "which", lambda name: None)
    result = tool(mcp, "watch_sources")()
    assert result["count"] == 2
    assert [s["source"] for s in result["sources"]] == ["process", "timer"]
    reasons = {"github": "gh is not on PATH", "http_probe": "WATCHWIRE_PROBE_HOSTS is unset",
               "azure": "az is not installed", "mcp": "WATCHWIRE_MCP_SERVERS is unset"}
    for entry in result["unavailable"]:
        assert "You are welcome to ask for it: tell ops@node-a that you want %s," % entry["source"] in entry["ask"]
        assert entry.pop("needs") == availability.needs(entry["source"])
        assert entry.pop("ask") and entry.pop("use_for") == server.USE_FOR[entry["source"]]
    assert result["mcp_servers"] == []
    expected = [{"source": s, "reason": reasons.get(s, "no MCP base is set")}
                for s in sorted(SOURCES) if s not in ("process", "timer")]
    assert result["unavailable"] == expected


@pytest.mark.real_availability
def test_watch_add_refuses_a_jira_watch_without_an_mcp_base(store, mcp):
    add = tool(mcp, "watch_add")
    with pytest.raises(ValueError, match=exact(
            "source jira is not available on this instance: no MCP base is set. It is built, it is just not set up here "
            "yet. You are welcome to ask for it: tell ops@node-a that you want jira, and what should wake you.")):
        add(watch_id="j9", source="jira", target={"key": "X-1"}, owner=OWNER_A, confirmed=True)
    assert store.list(OWNER_A, state="all") == []


@pytest.mark.real_availability
def test_watch_add_accepts_a_process_watch_without_an_mcp_base(store, mcp):
    tool(mcp, "watch_add")(watch_id="pr9", source="process", target=process_target(),
                           owner=OWNER_A, confirmed=True)
    assert store.get("pr9")["source"] == "process"


@pytest.mark.real_availability
def test_watch_add_refuses_an_unserved_owner_before_probing(store, mcp, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")
    probes = []
    monkeypatch.setattr(availability, "_opener", lambda: probes.append(1))
    with pytest.raises(ValueError, match=OWNER_REFUSED):
        tool(mcp, "watch_add")(watch_id="j7", source="jira", target={"key": "X-1"},
                               owner="a@other", confirmed=True)
    assert probes == []
    assert store.list(OWNER_A, state="all") == []


@pytest.mark.real_availability
def test_watch_add_refuses_a_missing_target_key_before_probing(store, mcp, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")
    probes = []
    monkeypatch.setattr(availability, "_opener", lambda: probes.append(1))
    with pytest.raises(ValueError, match=exact("target missing: key")):
        tool(mcp, "watch_add")(watch_id="j6", source="jira", target={}, owner=OWNER_A,
                               confirmed=True)
    assert probes == []
    assert store.list(OWNER_A, state="all") == []


@pytest.mark.real_availability
def test_watch_add_refuses_a_jira_watch_when_its_mount_does_not_answer(store, mcp, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")
    monkeypatch.setenv("WATCHWIRE_NO_AUTH", "1")

    def urlopen(req, context=None, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(availability, "_opener", lambda: types.SimpleNamespace(open=urlopen))
    with pytest.raises(ValueError, match=exact(
            "source jira is not available on this instance: mount atlassian-mcp does not answer. It is set up here but did "
            "not answer just now. Try again in a few minutes. If it still does not answer, tell ops@node-a.")):
        tool(mcp, "watch_add")(watch_id="j8", source="jira", target={"key": "X-1"},
                               owner=OWNER_A, confirmed=True)
    assert store.list(OWNER_A, state="all") == []


def test_watch_add_refuses_a_chat_target_the_poller_cannot_run(store, mcp):
    add = tool(mcp, "watch_add")
    for target, message in (({"id": "19:x", "match": "("}, "chat match does not compile"),
                            ({"id": "19:x", "text_chars": "x"}, "chat text_chars must be"),
                            ({"id": "19:x", "max_messages": 0}, "chat max_messages must be"),
                            ({"id": "19:x", "flags": [{}]}, "chat flag label must be")):
        with pytest.raises(ValueError, match=re.escape(message)):
            add(watch_id="c9", source="chat", target=target, owner=OWNER_A, confirmed=True)
    with pytest.raises(KeyError):
        store.get("c9")


def test_watch_add_refuses_a_servicenow_query_in_sys_id(store, mcp):
    with pytest.raises(ValueError, match="sys_id must be 32 lower-case hex characters"):
        tool(mcp, "watch_add")(watch_id="sn9", source="servicenow",
                               target={"table": "incident", "sys_id": "x^ORactive=true"},
                               owner=OWNER_A, confirmed=True)


# instructions saved on a watch

TOLD = "Close a wake with no link in it.\nOtherwise follow topic release-review-steps-for-the-web-team-2026-01-05."


def add(mcp, **kwargs):
    args = {"watch_id": "t1", "source": "jira", "target": {"key": "X-1"}, "owner": OWNER_A}
    return tool(mcp, "watch_add")(**{**args, **kwargs})


def test_instructions_are_previewed_saved_and_read_back(store, mcp):
    preview = add(mcp, instructions=TOLD)
    assert preview["confirmation_required"] is True
    assert preview["target"]["instructions"] == TOLD
    assert store.poll_set() == {}
    assert add(mcp, instructions=TOLD, confirmed=True)["added"]["instructions"] == TOLD
    assert tool(mcp, "watch_list")(OWNER_A)["watches"][0]["instructions"] == TOLD


def test_a_watch_without_instructions_reads_back_null(store, mcp):
    assert add(mcp, confirmed=True)["added"]["instructions"] is None
    assert tool(mcp, "watch_list")(OWNER_A)["watches"][0]["instructions"] is None


@pytest.mark.parametrize("bad,message", [
    ("", "must not be empty"),
    (" \n\t ", "must not be empty"),
    ("x" * 4001, "are 4001 characters, at most 4000"),
    ("stop\x1b[2J", "control characters"),
    ("nul\x00", "control characters"),
    (7, "must be text"),
])
def test_bad_instructions_are_refused_before_the_preview(store, mcp, bad, message):
    for confirmed in (False, True):
        with pytest.raises(ValueError, match=message):
            add(mcp, instructions=bad, confirmed=confirmed)
    assert store.poll_set() == {}


def test_the_longest_instructions_are_accepted(mcp):
    assert len(add(mcp, instructions="x" * server.INSTRUCTIONS_MAX, confirmed=True)["added"]["instructions"]) == 4000


def test_instruction_line_breaks_become_newlines():
    assert server.clean_instructions("\na\r\nb\u2028c\td\n") == "a\nb\nc\td"


def test_adding_a_watch_logs_the_size_of_its_instructions_never_the_text(mcp, caplog):
    caplog.set_level("INFO")
    add(mcp, instructions=TOLD)
    assert "watch added" not in caplog.text
    add(mcp, instructions=TOLD, confirmed=True)
    assert "watch added id=t1 source=jira instructions_chars=%d" % len(TOLD) in caplog.text
    assert OWNER_A not in caplog.text
    assert "release-review" not in caplog.text


def test_tool_texts_tell_an_agent_how_to_use_instructions(mcp):
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    doc = tools["watch_add"].description
    for words in ("INSTRUCTIONS:", "approve nothing", "watch_edit changes a watch"):
        assert words in doc, words
    schema = sdk_names.schema(tools["watch_add"])["properties"]["instructions"]["description"]
    for words in ("at most %d characters" % server.INSTRUCTIONS_MAX, "Never a credential", "Example:"):
        assert words in schema, words
    assert "instructions" not in sdk_names.schema(tools["watch_add"])["required"]
    assert "instructions" in tools["watch_list"].description
    assert "INSTRUCTIONS lines" in mcp.instructions and "never approve" in mcp.instructions


def test_watch_add_tells_an_agent_about_skip_openings(store, mcp):
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    target = sdk_names.schema(tools["watch_add"])["properties"]["target"]["description"]
    assert "skip_openings" in target and "wakes nobody" in target and "text_chars" in target
    chat = {"id": "19:x@thread.v2", "skip_openings": ["[routing]"]}
    assert add(mcp, source="chat", target=chat)["target"]["target"] == chat
    with pytest.raises(ValueError, match="skip_openings must be a list"):
        add(mcp, source="chat", target={"id": "19:x@thread.v2", "skip_openings": [""]})


def test_watch_report_takes_as_many_names_as_a_node_may_hold(mcp):
    from watchwire_mcp.checks import MAX_CHECKS
    report = tool(mcp, "watch_report")
    report("node-a", {"p%d" % i: True for i in range(MAX_CHECKS)})
    with pytest.raises(ValueError, match=exact("report must have at most %d processes" % MAX_CHECKS)):
        report("node-a", {"p%d" % i: True for i in range(MAX_CHECKS + 1)})


def test_no_tool_description_says_target_shape(mcp):
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert "watch_sources first for the target keys" in " ".join(tools["watch_add"].description.split())
    for name, one in tools.items():
        assert "target shape" not in " ".join((one.description or "").split()), name
