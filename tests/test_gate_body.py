"""The 403 layer and a caller with no valid bearer: how much of a body it reads, and for how long."""
import asyncio
import hashlib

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


def run(chunks, length=None, receive=None):
    """Drive the layer with body chunks. Returns (status, headers, chunks read, body the app got)."""
    read, sent, passed = [], [], []
    queue = list(chunks)

    async def feed():
        chunk = queue.pop(0)
        read.append(len(chunk))
        return {"type": "http.request", "body": chunk, "more_body": bool(queue)}

    async def send(message):
        sent.append(message)

    async def app(app_scope, app_receive, app_send):
        passed.append((await app_receive())["body"])

    asyncio.run(GATE._refuse_or_pass(app, scope(length), receive or feed, send))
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
    assert server.TOKENLESS_MAX_HELD == 8388608 and server.TOO_MUCH_HELD == 503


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
        seen["held after the refusal"] = gate.tokenless_held
        release.set()
        await first
        seen["held at the end"] = gate.tokenless_held

    asyncio.run(scenario())
    assert seen == {"held while the first waits": 800, "status": [503], "held after the refusal": 800,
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
