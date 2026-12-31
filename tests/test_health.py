"""The container's health check: red when the web half is down, and red when the poll loop has stopped."""
import http.server
import os
import subprocess
import sys
import tempfile
import threading
import time

import log_checks
import pytest

from watchwire_mcp import health, poller
from watchwire_mcp.store import Store

OWNERS = ("a@node-b", "b@node-a", "c@node-a")


@pytest.fixture
def beat_file(tmp_path, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_DB", str(tmp_path / "watchwire.db"))
    return tmp_path / "watchwire.db.beat"


@pytest.fixture
def web(monkeypatch):
    """A web half that answers the status in web.status."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/mcp"
            self.send_response(self.server.status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    served = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    served.status = 405
    monkeypatch.setenv("WATCHWIRE_PORT", str(served.server_port))
    threading.Thread(target=served.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield served
    served.shutdown()
    served.server_close()


class Stop:
    """Ends the loop after a number of rounds, without waiting."""

    def __init__(self, rounds):
        self.left = rounds

    def is_set(self):
        return self.left <= 0

    def wait(self, seconds):
        self.left -= 1


@pytest.mark.parametrize("status, good", [(405, True), (406, True), (200, False), (404, False), (421, False),
                                          (500, False)])
def test_only_405_or_406_counts_as_a_live_web_half(beat_file, web, status, good, caplog):
    health.beat()
    web.status = status
    assert health.main() == (0 if good else 1)
    assert ("unhealthy: http: status %d" % status in caplog.text) is not good


def test_a_web_half_that_does_not_listen_is_red(beat_file, web, caplog):
    health.beat()
    web.shutdown()
    web.server_close()
    assert health.main() == 1
    assert "unhealthy: http: URLError" in caplog.text


def test_a_proxy_setting_does_not_stand_between_the_check_and_the_service(beat_file, web, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    assert health.http_fault() is None


def test_a_live_web_half_does_not_hide_a_stopped_loop(beat_file, web, caplog):
    health.beat()
    old = time.time() - health.BEAT_LIMIT_SECONDS - 5
    os.utime(beat_file, (old, old))
    assert health.main() == 1
    assert "unhealthy: poll loop: last beat 30" in caplog.text


def test_a_missing_beat_is_red(beat_file, web, caplog):
    assert health.main() == 1
    assert "unhealthy: poll loop: no beat file (FileNotFoundError)" in caplog.text


def test_the_limit_is_the_edge_on_both_sides(beat_file):
    health.beat()
    at = os.stat(beat_file).st_mtime
    limit = health.BEAT_LIMIT_SECONDS
    assert health.poller_fault(clock=lambda: at + limit) is None
    assert health.poller_fault(clock=lambda: at + limit + 1)
    assert health.poller_fault(clock=lambda: at - limit - 1)  # a beat from the future proves nothing


def test_a_second_beat_renews_the_first(beat_file):
    health.beat()
    os.utime(beat_file, (1000, 1000))
    health.beat()
    assert health.poller_fault() is None


def test_a_beat_that_cannot_be_written_does_not_raise(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("WATCHWIRE_DB", str(tmp_path / "gone" / "watchwire.db"))
    health.beat()
    assert "poll beat not written: FileNotFoundError" in caplog.text


def loop(beats, step=None, store=None, send=None):
    p = poller.Poller(store, send, beat=lambda: beats.append(1))
    if step is not None:
        p.step = step
    return p


def test_the_loop_beats_at_its_start_and_after_each_good_round():
    beats, seen = [], []
    loop(beats, step=lambda: seen.append(len(beats))).run(Stop(3))
    assert seen == [1, 2, 3]
    assert len(beats) == 4


def test_a_loop_whose_rounds_all_fail_does_not_beat():
    def step():
        raise RuntimeError("boom")

    beats = []
    loop(beats, step=step).run(Stop(3))
    assert len(beats) == 1


def test_a_round_beats_after_each_wake_so_many_slow_ones_stay_green(tmp_path):
    store = Store(str(tmp_path / "w.db"))
    for n, owner in enumerate(OWNERS):
        store.add("t%d" % n, "timer", {"every": "1d"}, owner, now=1000, cursor={"next": 1000, "ticks": 0})
    beats, at_send = [], []

    def send(owner, body):
        at_send.append(len(beats))
        return owner != OWNERS[1]  # a wake that is not taken is still a loop that moves

    loop(beats, store=store, send=send).step()
    assert at_send == [0, 1, 2]
    assert len(beats) == 3


def test_the_server_hands_the_poller_the_real_beat():
    code = ("from watchwire_mcp import health, poller, server\n"
            "class P:\n"
            "    def __init__(self, store, send, beat): print(beat is health.beat, flush=True)\n"
            "    def run(self, stop): pass\n"
            "poller.Poller = P\n"
            "poller.start_runtime = lambda token: None\n"
            "import uvicorn; uvicorn.run = lambda *a, **k: None\n"
            "server.main()\n")
    with tempfile.TemporaryDirectory() as home:
        env = log_checks.Env((k, v) for k, v in os.environ.items() if not k.startswith("WATCHWIRE_"))
        env.update(HOME=home, WATCHWIRE_HOSTS="node-a", WATCHWIRE_SENDER="relay@node-a",
                   WATCHWIRE_OWNER="ops@node-a", WATCHWIRE_DB=os.path.join(home, "w.db"),
                   WATCHWIRE_ADMIN_TOKEN="test-token-" + "6" * 21)
        ran = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert ran.stdout == "True\n", ran.stderr


def test_run_as_a_program_it_exits_1_and_says_why(beat_file, web):
    env = log_checks.Env(os.environ)
    ran = subprocess.run([sys.executable, "-m", "watchwire_mcp.health"], env=env, capture_output=True, text=True,
                         timeout=60)
    assert ran.returncode == 1 and "unhealthy: poll loop: no beat file" in ran.stderr
    health.beat()
    ran = subprocess.run([sys.executable, "-m", "watchwire_mcp.health"], env=env, capture_output=True, text=True,
                         timeout=60)
    assert ran.returncode == 0 and ran.stderr.rstrip().endswith("healthy")


class Ticks:
    """A stop flag for the watchdog: a number of ticks, then stopped."""

    def __init__(self, ticks):
        self.left = ticks
        self.waits = []

    def wait(self, seconds):
        self.waits.append(seconds)
        self.left -= 1
        return self.left < 0


def test_the_watchdog_ends_the_process_only_past_its_limit(caplog):
    ended = []
    limit = health.STUCK_LIMIT_SECONDS
    health.end_if_stuck(lambda: 1000, Ticks(1), clock=lambda: 1000 + limit, end=ended.append)
    assert ended == [] and "stuck" not in caplog.text
    ticks = Ticks(5)
    health.end_if_stuck(lambda: 1000, ticks, clock=lambda: 1001 + limit, end=ended.append)
    assert ended == [health.STUCK_EXIT] and ticks.waits == [health.STUCK_TICK_SECONDS]
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == ["poll loop stuck: last moved 901 s ago, limit 900 s, ending the process"]


def test_the_watchdog_waits_well_past_the_health_check_and_ends_with_a_failure():
    assert health.STUCK_LIMIT_SECONDS >= 3 * health.BEAT_LIMIT_SECONDS
    assert health.STUCK_EXIT != 0


@pytest.mark.parametrize("fails", [False, True])
def test_each_round_is_a_move_and_so_is_one_that_fails(monkeypatch, fails):
    now = [5000.0]
    monkeypatch.setattr(poller.time, "monotonic", lambda: now[0])
    seen = []

    def step():
        seen.append(p.moved)
        now[0] += 800  # slow, and under the limit
        if fails:
            raise RuntimeError("boom")

    p = loop([], step=step)
    now[0] += 50
    p.run(Stop(3))
    assert seen == [5050.0, 5850.0, 6650.0]


def test_each_wake_in_a_round_is_a_move(monkeypatch, tmp_path):
    now = [5000.0]
    monkeypatch.setattr(poller.time, "monotonic", lambda: now[0])
    store = Store(str(tmp_path / "w.db"))
    for n, owner in enumerate(OWNERS):
        store.add("t%d" % n, "timer", {"every": "1d"}, owner, now=1000, cursor={"next": 1000, "ticks": 0})
    ages = []

    def send(owner, body):
        now[0] += 800
        ages.append(now[0] - p.moved)
        return True

    p = loop([], store=store, send=send)
    p.step()
    assert ages == [800, 800, 800]


# The real main(), poller loop and watchdog, with the limits cut short. Only the round and the web server are stand-ins.
WATCHED = """
import threading, time
import uvicorn
from watchwire_mcp import health, poller, server
health.STUCK_LIMIT_SECONDS = 1
health.STUCK_TICK_SECONDS = 0.1
poller.start_runtime = lambda token: None
run = poller.Poller.run
poller.Poller.run = lambda self, stop: run(self, stop, tick=0.1)
def stuck(self):
    threading.Event().wait()
def failing(self):
    raise RuntimeError("boom")
poller.Poller.step = %s
uvicorn.run = lambda *a, **k: time.sleep(%d)
server.main()
print("main returned", flush=True)
"""


@pytest.mark.parametrize("round_, serves, code", [("stuck", 60, health.STUCK_EXIT), ("failing", 4, 0)])
def test_a_stuck_loop_ends_the_real_service_and_a_failing_one_does_not(tmp_path, round_, serves, code):
    env = log_checks.Env((k, v) for k, v in os.environ.items() if not k.startswith("WATCHWIRE_"))
    env.update(HOME=str(tmp_path), WATCHWIRE_HOSTS="node-a", WATCHWIRE_SENDER="relay@node-a",
               WATCHWIRE_OWNER="ops@node-a", WATCHWIRE_DB=str(tmp_path / "w.db"),
               WATCHWIRE_ADMIN_TOKEN="test-token-" + "6" * 21)
    ran = subprocess.run([sys.executable, "-c", WATCHED % (round_, serves)], env=env, capture_output=True, text=True,
                         timeout=55)
    assert ran.returncode == code, ran.stderr
    assert ("poll loop stuck: last moved " in ran.stderr) is (code != 0), ran.stderr
    assert ("main returned" in ran.stdout) is (code == 0)
