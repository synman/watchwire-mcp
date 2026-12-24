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
