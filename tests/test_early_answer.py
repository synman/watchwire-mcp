"""The outermost layer: an answer that starts before the request body has ended, over a real socket and alone."""
import asyncio
import hashlib
import http.client
import socket
import threading
import time

import pytest

from watchwire_mcp import sdk, server
from watchwire_mcp.store import Store

TOKEN = "test-token-" + "5" * 21
CAP = server.TOKENLESS_MAX_BODY
CHUNK = {"type": "http.request", "body": b"x", "more_body": True}
LAST = {"type": "http.request", "body": b"x"}
GONE = {"type": "http.disconnect"}


@pytest.fixture(scope="module")
def port(tmp_path_factory):
    """One live service for the file. It keeps nothing between requests."""
    import uvicorn

    store = Store(str(tmp_path_factory.mktemp("store") / "watch.db"))
    gate = server.AdminTokenGate(hashlib.sha256(TOKEN.encode("utf-8")).hexdigest())
    app = server.build_http_app(server.build_server(store), gate)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    live = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
    thread = threading.Thread(target=live.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not live.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert live.started
    yield sock.getsockname()[1]
    live.should_exit = True
    thread.join(timeout=10)


def head(method="POST", path="/mcp", length=100, **headers):
    sent = {"Host": "127.0.0.1:8791", "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "Content-Length": length, **headers}
    lines = "".join("%s: %s\r\n" % pair for pair in sent.items())
    return ("%s %s HTTP/1.1\r\n%s\r\n" % (method, path, lines)).encode()


def until_closed(port, data):
    """What the service sends until it closes. The socket's 3 s limit, which fails the test, is under
    uvicorn's own 5 s keep-alive limit, which would close it with or without the header."""
    with socket.create_connection(("127.0.0.1", port), timeout=3) as conn:
        conn.sendall(data)
        answer = b""
        while part := conn.recv(4096):
            answer += part
    return answer


BEARER = {"Authorization": "Bearer " + TOKEN}


@pytest.mark.parametrize("method, path, headers, status", [
    ("POST", "/mcp", {"Host": "evil.example.com", **BEARER}, 421),
    ("POST", "/no-such-path", {}, 404),
    ("POST", "/no-such-path", BEARER, 404),
    ("GET", "/no-such-path", {}, 404),
    ("PUT", "/no-such-path", {}, 404),
])
def test_an_early_answer_closes_the_connection_with_the_body_still_unsent(
        port, monkeypatch, method, path, headers, status):
    """The router and the Host check are held to it as this service's own refusals are."""
    if status == 421 and sdk.SDK_MAJOR == 2:
        pytest.skip("mcp 2.x reads the whole body, under its own cap, before it looks at the Host")
    monkeypatch.setattr(server, "DROPPED_BODY_SECONDS", 0.2)
    answer = until_closed(port, head(method, path, **headers))
    assert answer.startswith(b"HTTP/1.1 %d " % status), answer
    assert answer.lower().count(b"\r\nconnection: close\r\n") == 1, answer


def test_a_stalled_body_is_408_and_closes(port, monkeypatch):
    monkeypatch.setattr(server, "TOKENLESS_BODY_SECONDS", 0.2)
    monkeypatch.setattr(server, "DROPPED_BODY_SECONDS", 0.2)
    answer = until_closed(port, head() + b" ")
    assert answer.startswith(b"HTTP/1.1 408 ") and b"\r\nconnection: close\r\n" in answer.lower(), answer


def test_an_early_answer_waits_for_the_body_and_leaves_a_read_connection_open(port):
    """Closed with body bytes still to come, the connection is reset and the client loses the answer."""
    with socket.create_connection(("127.0.0.1", port), timeout=0.5) as conn:
        conn.sendall(head(path="/no-such-path") + b" " * 50)
        with pytest.raises(socket.timeout):
            conn.recv(4096)
        conn.settimeout(3)
        # The second request goes over the same connection.
        for rest in (b" " * 50, head(path="/no-such-path", length=10) + b" " * 10):
            conn.sendall(rest)
            answer = b""
            while not answer.endswith(b"Not Found"):
                part = conn.recv(4096)
                assert part, answer
                answer += part
            assert answer.startswith(b"HTTP/1.1 404 ") and b"connection: close" not in answer.lower(), answer


@pytest.mark.parametrize("path, size, calls, status", [
    ("/no-such-path", 60, 100, 404), ("/no-such-path", 64 * 1024, 40, 404), ("/no-such-path", CAP, 20, 404),
    ("/mcp", CAP + 64 * 1024, 20, 413), ("/mcp", 4 * 1024 * 1024 + 1, 20, 413)])
def test_no_early_answer_is_lost_to_a_reset(port, path, size, calls, status):
    """One new connection per call. With a close at once, up to 42 in 100 were lost at 1 MiB."""
    got = []
    for _ in range(calls):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("POST", path, body=b" " * size, headers={"Host": "127.0.0.1:8791"})
            got.append(conn.getresponse().status)
        finally:
            conn.close()
    assert got == [status] * calls


def test_no_answer_to_a_good_bearer_over_the_sdks_own_4_mib_is_lost(port):
    """The gate lets this body through. The SDK refuses it unread, so the outermost layer drops all of it."""
    got = []
    for _ in range(20):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("POST", "/mcp", body=b" " * (4 * 1024 * 1024 + 1), headers={
                "Host": "127.0.0.1:8791", "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream", **BEARER})
            got.append(conn.getresponse().status)
        finally:
            conn.close()
    # mcp 1.27.0 has no size limit of its own: it reads this body and finds no JSON.
    assert got == [413 if sdk.SDK_MAJOR == 2 else 400] * 20


def drive(headers, messages, answer_headers=(), app_reads=0):
    """The layer alone, over an app that answers after app_reads reads: (how much was read, the headers sent)."""
    left, sent = list(messages), []

    async def app(scope, receive, send):
        for _ in range(app_reads):
            await receive()
        await send({"type": "http.response.start", "status": 404, "headers": list(answer_headers)})

    async def receive():
        return left.pop(0)  # raises once the layer reads past the end

    async def send(message):
        sent.append(message)

    asyncio.run(server.EarlyAnswer(app)({"type": "http", "headers": headers}, receive, send))
    return len(messages) - len(left), sent[0]["headers"]


def test_an_early_answer_stops_reading_past_the_cap():
    """Eight chunks of 1 MiB are at the cap and the ninth passes it."""
    chunk = {"type": "http.request", "body": b"x" * (1024 * 1024), "more_body": True}
    assert drive([(b"transfer-encoding", b"chunked")], [chunk] * 12) == (9, [(b"connection", b"close")])


@pytest.mark.parametrize("headers, messages, read, sent", [
    # With no body, or an empty one, nothing is read: a stream's own wait for a disconnect must get that message.
    ([], [GONE], 0, []),
    ([(b"content-length", b"0")], [GONE], 0, []),
    ([(b"content-length", b"2")], [CHUNK, LAST], 2, []),
    ([(b"transfer-encoding", b"chunked")], [CHUNK, LAST], 2, []),
    # A caller that went away ends the read.
    ([(b"content-length", b"3")], [CHUNK, GONE], 2, [(b"connection", b"close")]),
])
def test_only_a_body_that_was_announced_is_read(headers, messages, read, sent):
    assert drive(headers, messages) == (read, sent)


def test_a_body_the_app_read_to_its_end_is_not_read_again():
    """Read again, the call would wait for the next message and then close a connection that is still good."""
    assert drive([(b"content-length", b"2")], [CHUNK, LAST, GONE], app_reads=2) == (2, [])


def test_the_close_replaces_the_answers_own_connection_header():
    kept = (b"allow", b"POST")
    assert drive([(b"content-length", b"3")], [GONE], [(b"Connection", b"keep-alive"), kept]) == (
        1, [kept, (b"connection", b"close")])


def test_the_layer_reads_on_for_the_documented_2_seconds_and_8_mib():
    assert (server.DROPPED_BODY_SECONDS, server.DROPPED_MAX_BODY) == (2.0, 8 * 1024 * 1024)
