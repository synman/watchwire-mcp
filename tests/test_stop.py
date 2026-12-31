"""A stop signal on the real server, in its own process: the poller is told and waited for, and one open
request cannot hold the stop."""
import os
import signal
import socket
import subprocess
import sys
import time

import log_checks
import pytest

from watchwire_mcp import server

TOKEN = "test-token-" + "6" * 21
# The real main() with the real web server. Only the poller is a stand-in: it takes a moment to finish its work. The limit for
# open requests is cut to one second, since each of these tests waits it out whole. The last test holds the real value.
CHILD = """
import time
from watchwire_mcp import poller, server

server.STOP_REQUESTS_SECONDS = 1

class SlowPoller:
    def __init__(self, store, send, beat): pass
    def run(self, stop):
        stop.wait()
        time.sleep(0.5)
        print("poller finished", flush=True)

poller.Poller = SlowPoller
poller.start_runtime = lambda token: None
server.main()
print("main returned", flush=True)
"""


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def live(tmp_path):
    port = free_port()
    env = log_checks.Env((k, v) for k, v in os.environ.items() if not k.startswith("WATCHWIRE_"))
    env.update(HOME=str(tmp_path), WATCHWIRE_HOSTS="node-a,node-b", WATCHWIRE_SENDER="watchwire-relay@node-b",
               WATCHWIRE_OWNER="ops@node-a", WATCHWIRE_DB=str(tmp_path / "watch.db"), WATCHWIRE_PORT=str(port),
               WATCHWIRE_ADMIN_TOKEN=TOKEN)
    child = subprocess.Popen([sys.executable, "-c", CHILD], env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
    deadline = time.monotonic() + 60
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            assert child.poll() is None and time.monotonic() < deadline, child.communicate(timeout=5)[0]
            time.sleep(0.05)
    yield child, port
    if child.poll() is None:
        child.kill()
    child.communicate()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_stop_with_a_request_open_ends_in_time_and_waits_for_the_poller(live, signum):
    child, port = live
    head = ("POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAuthorization: Bearer %s\r\nContent-Length: 100\r\n"
            "Content-Type: application/json\r\nAccept: application/json, text/event-stream\r\n\r\n{" % (port, TOKEN))
    with socket.create_connection(("127.0.0.1", port), timeout=5) as held:
        held.sendall(head.encode())
        held.settimeout(1)
        with pytest.raises(TimeoutError):
            held.recv(1)  # still open: the server waits for the other 99 bytes
        child.send_signal(signum)
        out = child.communicate(timeout=26)[0]
    assert "poller finished\nmain returned\n" in out, out
    assert child.returncode == 0, out


def test_the_limit_for_open_requests_is_the_five_seconds_of_the_install_guide():
    assert server.STOP_REQUESTS_SECONDS == 5
