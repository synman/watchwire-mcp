"""The SDK port and overlap safety: each test runs on whichever mcp SDK the interpreter has (1.x or 2.x)."""
import asyncio
import hashlib
import json
import logging
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing

import pytest
import uvicorn
from mcp import ClientSession
from starlette.testclient import TestClient

import sdk_names
from watchwire_mcp import mcpcall, sdk, server
from watchwire_mcp.store import Store

OWNER = "a@node-a"
TOKEN = "test-token-" + "2" * 21
TOKEN_HASH = hashlib.sha256(TOKEN.encode("utf-8")).hexdigest()
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL_NAMES = ["watch_add", "watch_edit", "watch_events", "watch_list", "watch_now", "watch_remove",
              "watch_report", "watch_sources", "watch_tick"]


@pytest.fixture(autouse=True)
def default_config(monkeypatch):
    for name in ("WATCHWIRE_ALLOWED_HOSTS", "WATCHWIRE_AGENT_URL", "WATCHWIRE_ADMIN_TOKEN"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "w.db"))


def raw(mcp, name):
    """The plain function under a tool, as the tests of the suite call it: the innermost one."""
    return sdk.registered_tools(mcp)[name].fn.__wrapped__


def race(n, work):
    """Run work(i) on n threads released together by a barrier. Each outcome is ("ok", value) or ("error", exc)."""
    barrier = threading.Barrier(n)
    outcomes = [None] * n

    def run(i):
        barrier.wait()
        try:
            outcomes[i] = ("ok", work(i))
        except Exception as exc:
            outcomes[i] = ("error", exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return outcomes


def free_port():
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def live(store, monkeypatch):
    """The real HTTP app on a local port, with the admin bearer. Yields the /mcp URL."""
    port = free_port()
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", "127.0.0.1:%d" % port)
    mcp = server.build_server(store)
    app = server.build_http_app(mcp, server.AdminTokenGate(TOKEN_HASH))
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not uv.started and time.time() < deadline:
        time.sleep(0.05)
    assert uv.started
    yield "http://127.0.0.1:%d/mcp" % port
    uv.should_exit = True
    thread.join(10)


def call_over_http(url, name, args):
    async def go():
        async with sdk_names.open_http(url, {"Authorization": "Bearer " + TOKEN}) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await session.call_tool(name, args)

    return asyncio.run(go())


def test_watch_list_refusal_text_reaches_the_client(live):
    result = call_over_http(live, "watch_list", {"owner": "a@other"})
    assert sdk_names.is_error(result) is True
    text = result.content[0].text
    assert "owner host not served: a@other. Served here: node-a or node-b" in text


def test_tool_error_is_logged_as_its_original_type_without_its_text(live, caplog):
    caplog.set_level(logging.DEBUG)
    result = call_over_http(live, "watch_add", {"watch_id": None, "source": "jira",
                                                "target": {"key": "X-1", "x-marker": "x-marker"},
                                                "owner": OWNER})
    assert sdk_names.is_error(result) is True
    tool_records = [r for r in caplog.records if "tool watch_add failed" in r.getMessage()]
    assert tool_records, "the tool's wrapper wrote no failure record"
    assert all("error=ValueError" in r.getMessage() for r in tool_records)
    server_side = [r for r in caplog.records if r.name.startswith(("watchwire_mcp", "mcp.server"))]
    assert server_side
    for record in server_side:
        assert "x-marker" not in record.getMessage()
        assert record.exc_info is None
        assert "Traceback" not in record.getMessage()


def test_eight_threads_adding_one_id_store_one_row(store):
    def work(i):
        return store.add("same", "jira", {"key": "X-1"}, OWNER, days=7, now=1000)

    outcomes = race(8, work)
    kinds = sorted(kind for kind, _ in outcomes)
    assert kinds == ["error"] * 7 + ["ok"]
    refusals = {str(value) for kind, value in outcomes if kind == "error"}
    assert all(isinstance(value, ValueError) for kind, value in outcomes if kind == "error")
    assert refusals == {"watch already exists: same"}
    assert len(store.list(OWNER, state="all")) == 1


def test_two_process_adds_cannot_define_one_check_two_ways(store, monkeypatch):
    # The first add waits inside its checked step until the second add has entered it, so the overlap is forced.
    calls = {}
    both_locked = threading.Event()
    real_check = server._check_process_target

    def gated_check(target, store_):
        # watch_add runs the check twice; the second run is the one the lock guards.
        me = threading.get_ident()
        calls[me] = calls.get(me, 0) + 1
        if calls[me] == 2:
            if sum(1 for count in calls.values() if count >= 2) == 2:
                both_locked.set()
            else:
                both_locked.wait(1)
        return real_check(target, store_)

    monkeypatch.setattr(server, "_check_process_target", gated_check)
    add = raw(server.build_server(store), "watch_add")

    def work(i):
        check = {"name": "java", "kind": "process", "match": "java" if i == 0 else "javaw"}
        return add(watch_id="pr%d" % i, source="process",
                   target={"node": "node-a", "checks": [check]}, owner=OWNER, confirmed=True)

    outcomes = race(2, work)
    assert sorted(kind for kind, _ in outcomes) == ["error", "ok"]
    refused = [value for kind, value in outcomes if kind == "error"][0]
    assert isinstance(refused, ValueError)
    assert "already defined differently" in str(refused)
    assert len(store.list(OWNER, state="all")) == 1


@pytest.fixture
def debug_logging(caplog):
    """The log as WATCHWIRE_LOG_LEVEL=DEBUG leaves it: the product's own lines at DEBUG, the libraries at WARNING."""
    caplog.set_level(logging.DEBUG, logger="watchwire_mcp")
    return caplog


def test_a_tool_crash_is_logged_by_type_only_on_both_sdks(live, monkeypatch, debug_logging):
    caplog = debug_logging

    def crash(self, *args, **kwargs):
        raise sqlite3.OperationalError("PLANTEDMARK locked")

    monkeypatch.setattr(Store, "list", crash)
    call_over_http(live, "watch_list", {"owner": OWNER})
    formatter = logging.Formatter()
    lines = [formatter.format(record) for record in caplog.records]
    assert not any("PLANTEDMARK" in line for line in lines)
    assert any("tool watch_list failed error=OperationalError" in line for line in lines)
    if sdk.SDK_MAJOR == 2:
        assert any(record.name == "mcp.server.mcpserver.server"
                   and record.getMessage().startswith("mcp library line withheld file=server.py")
                   for record in caplog.records), "the SDK's own crash line must have been reached and withheld"


def test_an_argument_of_the_wrong_type_never_reaches_the_log(live, debug_logging):
    # On 1.x the reply echoes the bad value back to the caller who sent it. The log must not hold it.
    call_over_http(live, "watch_list", {"owner": ["ARGMARK7"]})
    lines = [logging.Formatter().format(record) for record in debug_logging.records]
    assert lines, "no log line at all: the check would prove nothing"
    assert not any("ARGMARK7" in line for line in lines), lines
    outcomes = [line for line in lines if "tool watch_list failed error=" in line]
    assert len(outcomes) == 1, lines  # refused before the tool runs: the wrapper writes its one line, with the name


def test_a_tokenless_request_leaves_no_line_holding_its_query(store, monkeypatch, caplog, capfd):
    # Started with the service's own web server settings, at INFO as the service runs.
    import urllib.error
    import urllib.request
    port = free_port()
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", "127.0.0.1:%d" % port)
    app = server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH))
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, **server.UVICORN_LOGGING))
    thread = threading.Thread(target=uv.run, daemon=True)
    caplog.set_level(logging.INFO)
    thread.start()
    try:
        deadline = time.time() + 10
        while not uv.started and time.time() < deadline:
            time.sleep(0.05)
        assert uv.started
        for method, data in (("GET", None), ("POST", b"{}")):
            request = urllib.request.Request("http://127.0.0.1:%d/mcp?next=QUERYMARK5" % port, data=data, method=method,
                                             headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(request, timeout=10).read()
            except urllib.error.HTTPError as answer:
                answer.read()
    finally:
        uv.should_exit = True
        thread.join(10)
    printed = capfd.readouterr()
    lines = [logging.Formatter().format(record) for record in caplog.records]
    assert "QUERYMARK5" not in printed.out + printed.err + "\n".join(lines)
    assert any("Uvicorn running" in line or "Started server" in line for line in lines + [printed.err, printed.out]), \
        "the web server's own start line must have been reached, so the log was being read"


@pytest.mark.parametrize("header", ["Host", "Origin"])
def test_a_refused_host_or_origin_never_reaches_the_log(live, debug_logging, header):
    import urllib.error
    import urllib.request
    value = "canaryhost9" if header == "Host" else "http://canaryorigin7"
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    request = urllib.request.Request(live, data=json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream", header: value})
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(request, timeout=10)
    refused.value.read()
    assert refused.value.code in (403, 421)
    lines = [logging.Formatter().format(record) for record in debug_logging.records]
    assert not any("canary" in line for line in lines), lines
    assert any("mcp library line withheld file=transport_security.py" in line for line in lines), \
        "the SDK's own refusal line must have been reached and withheld"


def test_a_rejected_request_never_puts_its_body_in_the_log(live, debug_logging):
    import urllib.error
    import urllib.request
    body = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": 123, "arguments": {"instructions": "BODYMARK1"}}}
    request = urllib.request.Request(live, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-03-26"})
    try:
        urllib.request.urlopen(request, timeout=10).read()
    except urllib.error.HTTPError as answer:
        answer.read()
    formatter = logging.Formatter()
    lines = [formatter.format(record) for record in debug_logging.records]
    assert not any("BODYMARK1" in line for line in lines)
    if sdk.SDK_MAJOR == 1:
        assert any("mcp library line withheld file=session.py" in line for line in lines), \
            "the 1.x SDK's own root-logger line must have been reached and withheld"


def test_a_stray_reply_and_an_unknown_tool_name_never_reach_the_log(live, debug_logging):
    import urllib.error
    import urllib.request
    body = {"jsonrpc": "2.0", "id": "MARKF", "result": {"x": "MARKF"}}
    request = urllib.request.Request(live, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-03-26"})
    try:
        urllib.request.urlopen(request, timeout=10).read()
    except urllib.error.HTTPError as answer:
        answer.read()
    call_over_http(live, "MARKH", {})
    formatter = logging.Formatter()
    lines = [formatter.format(record) for record in debug_logging.records]
    assert not any("MARKF" in line or "MARKH" in line for line in lines)
    if sdk.SDK_MAJOR == 1:
        assert any(record.name.startswith("mcp.") and "mcp library line withheld" in record.getMessage()
                   for record in debug_logging.records), "an SDK child logger's line must have been reached and withheld"


def test_instructions_name_the_skill_only_where_it_is_served(monkeypatch):
    monkeypatch.setattr(sdk, "skills_served", lambda: True)
    assert server.instructions().endswith(" " + server.SKILL_FALLBACK)
    assert "Skills: watching (first)" in server.SKILL_FALLBACK
    monkeypatch.setattr(sdk, "skills_served", lambda: False)
    text = server.instructions()
    assert "skill://" not in text and "watching" not in text and "Skills:" not in text
    assert text.endswith("This server serves no skill here; watch_sources gives each source's target keys.")
    assert len(text) <= 2048


def test_two_confirmed_removes_of_one_watch(store):
    store.add("rm1", "jira", {"key": "X-1"}, OWNER, days=7, now=1000)
    remove = raw(server.build_server(store), "watch_remove")

    outcomes = race(2, lambda i: remove(watch_id="rm1", owner=OWNER, confirmed=True))
    oks = [value for kind, value in outcomes if kind == "ok"]
    errors = [value for kind, value in outcomes if kind == "error"]
    assert oks == [{"removed": "rm1"}]
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError) and not isinstance(errors[0], KeyError)
    assert str(errors[0]) == "no such watch: rm1"


class GatedCounter(mcpcall.Client):
    """A Client whose n holds a value that two threads can read before either writes it.

    Each of the first two reads takes n's value, then waits at a two-party barrier. Both threads
    therefore read the same value before either writes it. A lone reader waits out the barrier
    timeout and continues, so a locked _id still finishes."""

    def __init__(self):
        self._value = 0
        self._reads = 0
        self._guard = threading.Lock()
        self._gate = threading.Barrier(2, timeout=0.5)

    @property
    def n(self):
        with self._guard:
            self._reads += 1
            gated = self._reads <= 2
        value = self._value
        if gated:
            try:
                self._gate.wait()
            except threading.BrokenBarrierError:
                pass
        return value

    @n.setter
    def n(self, value):
        self._value = value


def test_client_ids_are_distinct_across_threads():
    client = GatedCounter()
    outcomes = race(2, lambda i: client._id())
    assert [kind for kind, _ in outcomes] == ["ok", "ok"]
    assert sorted(value for _, value in outcomes) == [1, 2]


class ForgetBetween:
    """Stands in for mcpcall._LOCK. Releasing the lock after the first insert into _CLIENTS runs
    forget("m") on another thread and waits for it, so the forget lands exactly between an insert
    and the next statement, and no lock is held by the caller at that point."""

    def __init__(self, real):
        self.real = real
        self.fired = False

    def __enter__(self):
        self.real.acquire()
        return self

    def __exit__(self, *exc):
        self.real.release()
        if not self.fired and "m" in mcpcall._CLIENTS:
            self.fired = True
            forgetter = threading.Thread(target=mcpcall.forget, args=("m",))
            forgetter.start()
            forgetter.join(10)
        return False


def test_client_for_while_another_thread_forgets(monkeypatch):
    class FakeClient:
        def __init__(self, url=None, bearer=None):
            pass

    monkeypatch.setattr(mcpcall, "Client", FakeClient)
    monkeypatch.setattr(mcpcall, "mcp_url", lambda mount: "http://127.0.0.1:1/mcp")
    monkeypatch.setattr(mcpcall, "mcp_bearers", lambda: {})
    mcpcall.forget()
    hooked = ForgetBetween(mcpcall._LOCK)
    monkeypatch.setattr(mcpcall, "_LOCK", hooked)
    assert isinstance(mcpcall.client_for("m"), FakeClient)
    assert hooked.fired


def test_mcpcall_checks_and_config_import_without_mcp():
    code = ("import sys; sys.modules['mcp'] = None; "
            "import watchwire_mcp.mcpcall, watchwire_mcp.checks, watchwire_mcp.config")
    done = subprocess.run([sys.executable, "-c", code], cwd=APP_DIR, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_build_server_version_security_and_tool_names(store, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", "watch.example.test,127.0.0.1:1")
    mcp = server.build_server(store)
    assert sdk_names.server_version(mcp) == "0.5.10"
    security = sdk_names.transport_security(mcp)
    assert security.enable_dns_rebinding_protection is True
    assert security.allowed_hosts == ["watch.example.test", "127.0.0.1:1"]
    assert security.allowed_origins == ["https://watch.example.test", "https://127.0.0.1:1",
                                        "http://watch.example.test", "http://127.0.0.1:1"]
    assert sorted(sdk.registered_tools(mcp)) == sorted(TOOL_NAMES)
    assert all(tool.fn.__wrapped__ is not tool.fn for tool in sdk.registered_tools(mcp).values())


def test_refusing_keeps_name_doc_and_signature_on_a_tool(store):
    import inspect

    from watchwire_mcp import sdk

    def plain(owner: str) -> dict:
        """Say hi."""
        raise ValueError("bad " + owner)

    wrapped = sdk.refusing(plain)
    assert wrapped.__name__ == "plain" and wrapped.__doc__ == "Say hi."
    assert inspect.signature(wrapped) == inspect.signature(plain)
    with pytest.raises(sdk.ToolError, match="^bad x$") as info:
        wrapped("x")
    assert isinstance(info.value.__cause__, ValueError)


@pytest.mark.parametrize("kind", [ValueError, PermissionError, KeyError], ids=lambda kind: kind.__name__)
@pytest.mark.parametrize("shape", ["sync", "async"])
def test_each_refusal_a_tool_raises_reaches_the_caller_as_a_tool_error_with_its_own_text(kind, shape):
    # The store raises KeyError(watch_id) for a watch that is not there. Its text is the id, never repr's quotes.
    def plain(watch_id: str) -> dict:
        raise kind(watch_id)

    async def waited(watch_id: str) -> dict:
        raise kind(watch_id)

    wrapped = sdk.refusing(plain if shape == "sync" else waited)
    with pytest.raises(sdk.ToolError) as info:
        if shape == "sync":
            wrapped("w-1")
        else:
            asyncio.run(wrapped("w-1"))
    assert str(info.value) == "w-1" and type(info.value.__cause__) is kind


def test_an_error_that_is_no_refusal_is_not_turned_into_one():
    def plain() -> dict:
        raise RuntimeError("broken")

    with pytest.raises(RuntimeError):
        sdk.refusing(plain)()


def test_build_server_fails_loudly_when_the_registry_is_missing(store, monkeypatch):
    monkeypatch.setattr(server.sdk, "registered_tools", lambda mcp: mcp._tool_manager.no_such_registry)
    with pytest.raises(AttributeError, match="no_such_registry"):
        server.build_server(store)


def test_build_server_fails_loudly_when_no_tools_are_registered(store, monkeypatch):
    monkeypatch.setattr(server.sdk, "registered_tools", lambda mcp: {})
    with pytest.raises(RuntimeError, match="registered no tools"):
        server.build_server(store)


HOST = "watch.example.test"
ACCEPT = "application/json, text/event-stream"
META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "port-test", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {}}
LISTEN = {"notifications": {"toolsListChanged": True}}


@pytest.fixture
def mount(store, monkeypatch):
    """The server and its HTTP app with the admin gate, the way the service runs them."""
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", HOST)
    mcp = server.build_server(store)
    return mcp, server.build_http_app(mcp, server.AdminTokenGate(TOKEN_HASH))


def post(client, method, params, protocol, request_id=1):
    """A JSON-RPC POST to /mcp, sent as a 2025-03-26 request or as a 2026-07-28 request with no token."""
    headers = {"Accept": ACCEPT, "Host": HOST}
    if protocol == "2026":
        headers.update({"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": method})
        params = dict(params, _meta=META)
    else:
        headers["MCP-Protocol-Version"] = "2025-03-26"
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    return client.post("/mcp", json=body, headers=headers)


def post_within(seconds, send):
    """send() run on a thread; fails the test if it has not returned within seconds (a held stream never returns)."""
    box = {}
    thread = threading.Thread(target=lambda: box.update(answer=send()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "request held the connection open past %s seconds" % seconds
    return box["answer"]


def assert_listen_refused(answer):
    if sdk.SDK_MAJOR == 2:
        assert answer.headers["content-type"].startswith("application/json")
        assert answer.json()["error"]["code"] == -32601
    else:
        assert not (answer.status_code == 200 and "text/event-stream" in answer.headers["content-type"])


def test_bare_get_on_the_mount_answers_406_on_1x_and_405_on_2x(mount):
    with TestClient(mount[1]) as client:
        answer = client.get("/mcp", headers={"Host": HOST, "Accept": ""})
    assert answer.status_code == (405 if sdk.SDK_MAJOR == 2 else 406)


def test_tokenless_subscriptions_listen_opens_no_stream(mount):
    with TestClient(mount[1]) as client:
        answer = post_within(5, lambda: post(client, "subscriptions/listen", LISTEN, "2026"))
    assert_listen_refused(answer)


def test_hundred_tokenless_subscriptions_listen_posts_are_each_refused_and_none_holds_open(mount):
    with TestClient(mount[1]) as client:
        for i in range(100):
            answer = post_within(5, lambda: post(client, "subscriptions/listen", LISTEN, "2026", request_id=i))
            assert_listen_refused(answer)


@pytest.mark.parametrize("protocol", ["2025", "2026"])
def test_tokenless_watch_list_is_refused_and_its_body_does_not_run(mount, monkeypatch, protocol):
    mcp, http = mount
    runs = []
    real_list = Store.list

    def spy(self, *args, **kwargs):
        runs.append(1)
        return real_list(self, *args, **kwargs)

    monkeypatch.setattr(Store, "list", spy)
    raw(mcp, "watch_list")(OWNER, state="all", limit=10)
    assert len(runs) == 1, "the spy must count a real run of the body"
    with TestClient(http) as client:
        answer = post(client, "tools/call", {"name": "watch_list", "arguments": {"owner": OWNER}}, protocol)
    assert len(runs) == 1
    if sdk.SDK_MAJOR == 2 or protocol == "2025":
        assert answer.status_code == 403
        assert answer.json()["error"]["code"] == -32001
    else:
        assert answer.status_code in (400, 403)


def test_pyproject_version_equals_the_server_version(store):
    with open(os.path.join(APP_DIR, "pyproject.toml"), encoding="utf-8") as handle:
        project = re.search(r"^\[project\]\n(.*?)(?=^\[|\Z)", handle.read(), re.S | re.M).group(1)
    version = re.search(r'^version = "([^"]+)"$', project, re.M).group(1)
    assert sdk_names.server_version(server.build_server(store)) == version


def test_a_withheld_sdk_line_keeps_its_file_line_and_exception_type_only():
    path = os.path.join(sdk._SDK_DIR, "server", "anything.py")
    try:
        raise ValueError("CALLERTEXT")
    except ValueError:
        crashed = logging.LogRecord("mcp.x", logging.ERROR, path, 41, "crashed %s", ("CALLERTEXT",), sys.exc_info())
    plain = logging.LogRecord("mcp.x", logging.WARNING, path, 7, "said CALLERTEXT", (), None)
    for record in (crashed, plain):
        sdk._ROOT_LIBRARY_TEXT.filter(record)
    assert logging.Formatter().format(crashed) == "mcp library line withheld file=anything.py line=41 exception=ValueError"
    assert logging.Formatter().format(plain) == "mcp library line withheld file=anything.py line=7 exception=none"


def _outcome_lines(caplog, level, pattern):
    """The records of this process at the level whose message matches the pattern: the tool's outcome lines."""
    return [r.getMessage() for r in caplog.records if r.levelno == level and re.search(pattern, r.getMessage())]


def test_an_unknown_tool_writes_exactly_one_line_without_the_sent_name(live, debug_logging):
    call_over_http(live, "MARKU", {})
    lines = [logging.Formatter().format(r) for r in debug_logging.records]
    assert lines, "no log line at all: the check would prove nothing"
    assert not any("MARKU" in line for line in lines), lines
    outcomes = _outcome_lines(debug_logging, logging.WARNING, r"^tool <unknown> failed error=")
    assert len(outcomes) == 1, lines


def test_a_wrong_type_argument_writes_exactly_one_line_with_the_tool_name(live, debug_logging):
    call_over_http(live, "watch_list", {"owner": ["ARGMARK8"]})
    lines = [logging.Formatter().format(r) for r in debug_logging.records]
    assert lines, "no log line at all: the check would prove nothing"
    assert not any("ARGMARK8" in line for line in lines), lines
    outcomes = _outcome_lines(debug_logging, logging.WARNING, r"^tool watch_list failed error=")
    assert len(outcomes) == 1, lines


def test_a_normal_call_writes_exactly_one_outcome_line(live, debug_logging):
    call_over_http(live, "watch_sources", {})
    outcomes = _outcome_lines(debug_logging, logging.INFO, r"^tool watch_sources ok ms=")
    assert len(outcomes) == 1, [r.getMessage() for r in debug_logging.records]
    assert not _outcome_lines(debug_logging, logging.WARNING, r"^tool watch_sources failed")


def test_a_tool_that_raises_writes_exactly_one_outcome_line(live, debug_logging):
    call_over_http(live, "watch_add", {"watch_id": None, "source": "jira", "target": {"key": "X-1", "x": "x"},
                                       "owner": OWNER})
    outcomes = _outcome_lines(debug_logging, logging.WARNING, r"^tool watch_add failed error=ValueError ")
    assert len(outcomes) == 1, [r.getMessage() for r in debug_logging.records]
    assert not _outcome_lines(debug_logging, logging.INFO, r"^tool watch_add ok ")
