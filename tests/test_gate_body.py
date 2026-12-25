"""The 403 layer and a caller with no valid bearer: how much of a body it reads, and for how long."""
import asyncio
import hashlib
import json

import pytest

from watchwire_mcp import server

TOKEN = "test-token-" + "5" * 21
GATE = server.AdminTokenGate(hashlib.sha256(TOKEN.encode("utf-8")).hexdigest())
CAP = server.TOKENLESS_MAX_BODY
CALL = b'{"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "watch_list"}}'


def scope(length=None):
    headers = [(b"content-type", b"application/json")]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    return {"type": "http", "method": "POST", "path": "/mcp", "headers": headers}


def run(chunks, length=None, receive=None, extra=(), sink=None):
    """Drive the layer with body chunks. Returns (status, headers, chunks read, body the app got)."""
    read, sent, passed = [], [] if sink is None else sink, []
    request = scope(length)
    request["headers"] += extra
    queue = list(chunks)

    async def feed():
        chunk = queue.pop(0)
        read.append(len(chunk))
        return {"type": "http.request", "body": chunk, "more_body": bool(queue)}

    async def send(message):
        sent.append(message)

    async def app(app_scope, app_receive, app_send):
        passed.append((await app_receive())["body"])

    asyncio.run(GATE._refuse_or_pass(app, request, receive or feed, send))
    start = next((m for m in sent if m["type"] == "http.response.start"), None)
    status = start["status"] if start else None
    headers = dict(start["headers"]) if start else {}
    return status, headers, read, passed


def test_a_body_at_the_cap_is_read_whole_and_passed_on():
    body = b" " * (CAP - len(b"{}")) + b"{}"
    status, _, read, passed = run([body])
    assert status is None and passed == [body] and sum(read) == CAP


def test_one_byte_over_the_cap_is_a_413_and_the_app_never_runs():
    status, _, read, passed = run([b"x" * CAP, b"y", b"never read"])
    assert status == 413 and passed == []
    assert read == [CAP, 1], "it stops at the chunk that crosses the cap"


def test_a_stated_length_over_the_cap_is_a_413_with_no_byte_read():
    status, _, read, passed = run([b"x"], length=CAP + 1)
    assert status == 413 and read == [] and passed == []


@pytest.mark.parametrize("chunks, length", [([b"x"], CAP + 1), ([b"x" * CAP, b"y"], None)])
def test_a_body_over_the_cap_with_a_bearer_that_did_not_verify_is_a_403(chunks, length):
    """A client reads its token again on a 403 only, so a 413 would leave it with the old one."""
    stale = (b"authorization", b"Bearer " + b"o" * 32)
    status, headers, _, passed = run(chunks, length, extra=[stale])
    assert status == 403 and passed == []
    assert b"www-authenticate" not in headers


@pytest.mark.parametrize("sent, echoed", [
    ("7", 7), ('"a"', "a"), ('"\\ud800"', "\ud800"), ("NaN", None), ("Infinity", None), ("1.5", None), ("true", None),
    ("null", None), ('{"a": 1}', None), ("[1]", None)])
def test_the_403_echoes_only_a_string_or_integer_id(sent, echoed):
    sink = []
    call = ('{"jsonrpc": "2.0", "id": %s, "method": "tools/call", "params": {"name": "watch_list"}}' % sent).encode()
    status, _, _, passed = run([call], sink=sink)
    assert status == 403 and passed == []
    answer = json.loads(b"".join(m.get("body", b"") for m in sink))
    assert answer["id"] == echoed and type(answer["id"]) is type(echoed)
    assert answer["jsonrpc"] == "2.0" and answer["error"]["code"] == -32001


def test_a_stated_length_at_the_cap_is_read():
    status, _, read, passed = run([CALL], length=CAP)
    assert status == 403 and read == [len(CALL)] and passed == []


def test_a_tools_call_under_the_cap_is_still_a_403():
    status, _, _, passed = run([CALL])
    assert status == 403 and passed == []


def test_a_body_that_stalls_is_a_408_that_closes_the_connection(monkeypatch):
    monkeypatch.setattr(server, "TOKENLESS_BODY_SECONDS", 0.05)

    async def stall():
        await asyncio.sleep(30)

    status, headers, _, passed = run([], receive=stall)
    assert status == 408 and passed == []
    assert headers[b"connection"] == b"close"


def test_a_client_that_goes_away_gets_no_answer():
    async def gone():
        return {"type": "http.disconnect"}

    status, _, _, passed = run([], receive=gone)
    assert status is None and passed == []


@pytest.mark.parametrize("name", ["TOKENLESS_MAX_BODY", "TOKENLESS_BODY_SECONDS"])
def test_the_limits_are_the_documented_values(name):
    assert getattr(server, name) == {"TOKENLESS_MAX_BODY": 1048576, "TOKENLESS_BODY_SECONDS": 30.0}[name]
    assert server.TOKENLESS_MAX_HELD == 8388608 and server.TOO_MUCH_HELD == 503 and server.TOKENLESS_RETRY_SECONDS == 5


def test_the_shared_count_refuses_a_body_once_all_together_pass_the_limit(monkeypatch):
    """Many connections with no bearer: what they hold together is bounded, and given back when they end."""
    monkeypatch.setattr(server, "TOKENLESS_MAX_HELD", 1000)
    gate = server.AdminTokenGate(GATE._token_hash)
    seen = {}

    async def scenario():
        release = asyncio.Event()
        first_chunks = [b"a" * 800]

        async def first_receive():
            if first_chunks:
                return {"type": "http.request", "body": first_chunks.pop(), "more_body": True}
            await release.wait()
            return {"type": "http.disconnect"}

        async def second_receive():
            return {"type": "http.request", "body": b"b" * 300, "more_body": False}

        sent = []

        async def send(message):
            sent.append(message)

        async def app(*a):
            raise AssertionError("the app must not run")

        first = asyncio.ensure_future(gate._refuse_or_pass(app, scope(), first_receive, send))
        await asyncio.sleep(0.05)
        seen["held while the first waits"] = gate.tokenless_held
        await gate._refuse_or_pass(app, scope(), second_receive, send)
        seen["status"] = [m["status"] for m in sent if m["type"] == "http.response.start"]
        seen["retry"] = [dict(m["headers"]).get(b"retry-after") for m in sent if m["type"] == "http.response.start"]
        seen["held after the refusal"] = gate.tokenless_held
        release.set()
        await first
        seen["held at the end"] = gate.tokenless_held

    asyncio.run(scenario())
    assert seen == {"held while the first waits": 800, "status": [503], "retry": [b"5"], "held after the refusal": 800,
                    "held at the end": 0}


def test_a_body_under_the_shared_limit_gives_its_share_back_when_it_ends():
    gate = server.AdminTokenGate(GATE._token_hash)

    async def one():
        async def receive():
            return {"type": "http.request", "body": CALL, "more_body": False}

        async def send(message):
            pass

        await gate._refuse_or_pass(None, scope(), receive, send)

    asyncio.run(one())
    assert gate.tokenless_held == 0


@pytest.mark.parametrize("path,method", [("/mcp/", "POST"), ("//mcp", "POST"), ("/MCP", "POST"), ("/mcp", "PUT")])
def test_any_other_path_or_method_with_no_bearer_is_cut_off_at_the_cap(path, method):
    got = []

    async def app(app_scope, app_receive, app_send):
        while True:
            message = await app_receive()
            if message["type"] == "http.disconnect":
                return
            got.append(len(message.get("body", b"")))

    chunks = [b"x" * (CAP // 2)] * 6

    async def receive():
        return {"type": "http.request", "body": chunks.pop(), "more_body": True}

    async def send(message):
        pass

    wrapped = GATE.middleware(app, "/mcp")
    asyncio.run(wrapped({"type": "http", "method": method, "path": path, "headers": []}, receive, send))
    assert sum(got) == CAP and len(chunks) == 3, "two halves pass, the third chunk is read and dropped"


def test_a_request_with_the_bearer_is_not_counted_or_cut(monkeypatch):
    got = []

    async def app(app_scope, app_receive, app_send):
        got.append(len((await app_receive())["body"]))

    async def receive():
        return {"type": "http.request", "body": b"x" * (CAP * 3), "more_body": False}

    async def send(message):
        pass

    headers = [(b"authorization", ("Bearer " + TOKEN).encode())]
    wrapped = GATE.middleware(app, "/mcp")
    asyncio.run(wrapped({"type": "http", "method": "POST", "path": "/mcp", "headers": headers}, receive, send))
    assert got == [CAP * 3] and GATE.tokenless_held == 0


def other_path(receive, gate=GATE):
    got = []

    async def app(app_scope, app_receive, app_send):
        while True:
            message = await app_receive()
            got.append((message["type"], len(message.get("body", b"")), gate.tokenless_held))
            if message["type"] == "http.disconnect" or not message.get("more_body"):
                return

    async def send(message):
        pass

    wrapped = gate.middleware(app, "/mcp")
    asyncio.run(wrapped({"type": "http", "method": "POST", "path": "/mcp/", "headers": []}, receive, send))
    return got


def test_a_slow_body_on_another_path_is_cut_off_at_the_deadline(monkeypatch):
    monkeypatch.setattr(server, "TOKENLESS_BODY_SECONDS", 0.05)
    chunks = [b"x" * 10]

    async def drip():
        if chunks:
            return {"type": "http.request", "body": chunks.pop(), "more_body": True}
        await asyncio.sleep(30)

    assert [(kind, size) for kind, size, _ in other_path(drip)] == [("http.request", 10), ("http.disconnect", 0)]


def test_a_body_on_another_path_counts_in_the_shared_total_and_is_given_back(monkeypatch):
    monkeypatch.setattr(server, "TOKENLESS_MAX_HELD", 1000)
    gate = server.AdminTokenGate(GATE._token_hash)
    chunks = [b"c" * 300, b"b" * 600, b"a" * 300]

    async def receive():
        return {"type": "http.request", "body": chunks.pop(), "more_body": True}

    assert other_path(receive, gate) == [("http.request", 300, 300), ("http.request", 600, 900), ("http.disconnect", 0, 900)]
    assert gate.tokenless_held == 0


def test_a_whole_body_on_another_path_leaves_later_reads_alone(monkeypatch):
    """Once the body is whole the deadline is over: a later read waits for the client itself."""
    monkeypatch.setattr(server, "TOKENLESS_BODY_SECONDS", 0.05)
    real = {"type": "http.disconnect", "from": "the client"}
    seen = []

    async def app(app_scope, app_receive, app_send):
        seen.append(await app_receive())
        seen.append(await app_receive())

    async def receive():
        if not seen:
            return {"type": "http.request", "body": b"ok", "more_body": False}
        await asyncio.sleep(0.2)
        return real

    async def send(message):
        pass

    asyncio.run(GATE.middleware(app, "/mcp")({"type": "http", "method": "POST", "path": "/mcp/", "headers": []}, receive, send))
    assert seen[1] is real and GATE.tokenless_held == 0


def test_after_a_cut_on_another_path_nothing_more_is_read(monkeypatch):
    monkeypatch.setattr(server, "TOKENLESS_MAX_HELD", 1000)
    gate = server.AdminTokenGate(GATE._token_hash)
    chunks = [b"z" * 10] * 5 + [b"y" * 990, b"x" * 500]
    kinds = []

    async def app(app_scope, app_receive, app_send):
        for _ in range(4):
            kinds.append((await app_receive())["type"])

    async def receive():
        return {"type": "http.request", "body": chunks.pop(), "more_body": True}

    async def send(message):
        pass

    asyncio.run(gate.middleware(app, "/mcp")({"type": "http", "method": "POST", "path": "/mcp/", "headers": []}, receive, send))
    assert kinds == ["http.request"] + ["http.disconnect"] * 3 and len(chunks) == 5


def cut_on_another_path(gate, receive):
    """Drive a request with no bearer on another path into an app that answers a lost client the way a web
    framework's error layer does: it sends 500, then raises. Returns the response starts the client got."""
    starts = []

    async def app(app_scope, app_receive, app_send):
        while True:
            message = await app_receive()
            if message["type"] == "http.disconnect":
                await app_send({"type": "http.response.start", "status": 500, "headers": []})
                await app_send({"type": "http.response.body", "body": b"Internal Server Error"})
                raise RuntimeError("client went away")
            if not message.get("more_body"):
                await app_send({"type": "http.response.start", "status": 200, "headers": []})
                await app_send({"type": "http.response.body", "body": b"ok"})
                return

    async def send(message):
        if message["type"] == "http.response.start":
            starts.append((message["status"], dict(message["headers"])))

    wrapped = gate.middleware(app, "/mcp")
    asyncio.run(wrapped({"type": "http", "method": "POST", "path": "/whisper/deliver", "headers": []}, receive, send))
    return starts


def test_a_full_shared_count_on_another_path_is_503_from_the_layer_not_the_apps_500(monkeypatch):
    monkeypatch.setattr(server, "TOKENLESS_MAX_HELD", 100)
    gate = server.AdminTokenGate(GATE._token_hash)
    gate.tokenless_held = 100

    async def receive():
        return {"type": "http.request", "body": b"x" * 10, "more_body": False}

    [(status, headers)] = cut_on_another_path(gate, receive)
    assert status == 503 and headers[b"retry-after"] == b"5"
    assert gate.tokenless_held == 100, "it gives back only what it added, which is nothing"


def test_a_body_past_the_cap_on_another_path_is_413_from_the_layer():
    gate = server.AdminTokenGate(GATE._token_hash)
    chunks = [b"x" * CAP, b"x"]

    async def receive():
        return {"type": "http.request", "body": chunks.pop(), "more_body": True}

    assert [status for status, _ in cut_on_another_path(gate, receive)] == [413]
    assert gate.tokenless_held == 0


def test_a_slow_body_on_another_path_is_408_from_the_layer_with_the_connection_closed(monkeypatch):
    monkeypatch.setattr(server, "TOKENLESS_BODY_SECONDS", 0.05)
    gate = server.AdminTokenGate(GATE._token_hash)

    async def never():
        await asyncio.sleep(30)

    [(status, headers)] = cut_on_another_path(gate, never)
    assert status == 408 and headers[b"connection"] == b"close"


def test_a_good_request_on_another_path_keeps_the_apps_own_answer():
    gate = server.AdminTokenGate(GATE._token_hash)

    async def receive():
        return {"type": "http.request", "body": b"ok", "more_body": False}

    assert [status for status, _ in cut_on_another_path(gate, receive)] == [200]


def test_an_app_error_with_no_cut_still_reaches_the_caller_of_the_layer():
    gate = server.AdminTokenGate(GATE._token_hash)

    async def client_left():
        return {"type": "http.disconnect"}

    with pytest.raises(RuntimeError):
        cut_on_another_path(gate, client_left)


@pytest.mark.parametrize("path", ["/mcp", "/whisper/deliver"])
def test_a_reply_nobody_reads_gives_its_share_back_within_the_reply_time(monkeypatch, caplog, path):
    monkeypatch.setattr(server, "TOKENLESS_BODY_SECONDS", 0.05)
    monkeypatch.setattr(server, "TOKENLESS_REPLY_SECONDS", 0.1)
    gate = server.AdminTokenGate(GATE._token_hash)
    during = []

    async def app(app_scope, app_receive, app_send):
        await app_receive()
        during.append(gate.tokenless_held)
        await asyncio.sleep(30)  # a reply held up by a client that never reads

    async def receive():
        return {"type": "http.request", "body": b"x" * 500, "more_body": False}

    starts = []

    async def send(message):
        if message["type"] == "http.response.start":
            starts.append(message["status"])

    async def one():
        wrapped = gate.middleware(app, "/mcp")
        await asyncio.wait_for(wrapped({"type": "http", "method": "POST", "path": path, "headers": []}, receive, send), 5)

    with caplog.at_level("WARNING"):
        asyncio.run(one())
    assert during == [500] and gate.tokenless_held == 0
    assert starts == [504], "a cut before any reply started gets the layer's own status, never the web server's 500"
    assert any("tokenless reply cut off" in record.getMessage() for record in caplog.records)


def test_the_body_time_covers_the_whole_body_not_each_chunk(monkeypatch):
    # Ten chunks 0.05 s apart take 0.5 s. Each one beats a 0.2 s limit; the whole body does not.
    monkeypatch.setattr(server, "TOKENLESS_BODY_SECONDS", 0.2)
    left = [10]

    async def drip():
        await asyncio.sleep(0.05)
        left[0] -= 1
        return {"type": "http.request", "body": b"x", "more_body": left[0] > 0}

    status, headers, _, passed = run([], receive=drip)
    assert status == 408 and passed == []


@pytest.mark.parametrize("path", ["/mcp", "/whisper/deliver"])
def test_a_reply_cut_off_after_it_started_is_dropped_with_no_second_status(monkeypatch, path):
    monkeypatch.setattr(server, "TOKENLESS_BODY_SECONDS", 0.05)
    monkeypatch.setattr(server, "TOKENLESS_REPLY_SECONDS", 0.1)
    gate = server.AdminTokenGate(GATE._token_hash)
    starts = []

    async def app(app_scope, app_receive, app_send):
        await app_receive()
        await app_send({"type": "http.response.start", "status": 200, "headers": []})
        await asyncio.sleep(30)

    async def receive():
        return {"type": "http.request", "body": b"x", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            starts.append(message["status"])

    wrapped = gate.middleware(app, "/mcp")
    asyncio.run(wrapped({"type": "http", "method": "POST", "path": path, "headers": []}, receive, send))
    assert starts == [200] and gate.tokenless_held == 0
