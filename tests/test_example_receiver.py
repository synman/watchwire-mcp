"""The example delivery agent accepts what the service really sends, and refuses the rest."""

import importlib.util
import os
import threading
from http.server import HTTPServer

import pytest

from watchwire_mcp import wake

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "wake_receiver.py")
BEARER = "r" * 40


@pytest.fixture
def receiver():
    spec = importlib.util.spec_from_file_location("wake_receiver", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.Receiver.bearer = BEARER
    server = HTTPServer(("127.0.0.1", 0), module.Receiver)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield "http://127.0.0.1:%d" % server.server_port
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_a_wake_is_accepted_and_shown(receiver, capsys):
    writer = wake.agent_writer(receiver, BEARER)
    assert wake.send("me@node-a", "NEW w1 src=process :: Process api down on node-a", writer=writer) is True
    assert "--- wake for me@node-a\nNEW w1 src=process :: Process api down on node-a" in capsys.readouterr().out


def test_a_wrong_bearer_is_refused_so_the_wake_is_kept(receiver, capsys):
    assert wake.send("me@node-a", "NEW x", writer=wake.agent_writer(receiver, "x" * 40)) is False
    assert "wake for" not in capsys.readouterr().out
