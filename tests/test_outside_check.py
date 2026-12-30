import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("outside_check", APP / "outside" / "outside_check.py")
oc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oc)


def make_config(tmp_path, **over):
    cfg = {"label": "host", "routes": [{"url": "https://h.example/a", "code": 406}],
           "control": {"host": "ctl.example", "port": 1}, "to": "obs@n", "from_addr": "oc@n",
           "reply_to": "oc@n", "whisper_python": "/py", "whisper_server": "/srv.py",
           "state_path": str(tmp_path / "state.json"), "misses_to_alarm": 2}
    cfg.update(over)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    return oc.load_config(str(path))


def curl(code):
    return lambda argv, **kw: subprocess.CompletedProcess(argv, 0, str(code), "")


class Conn:
    def close(self):
        pass


def ctl_up(addr, timeout=None):
    return Conn()


def ctl_down(addr, timeout=None):
    raise OSError("no route")


class Sender:
    def __init__(self, ids):
        self.ids = list(ids)
        self.bodies = []

    def __call__(self, body):
        self.bodies.append(body)
        return self.ids.pop(0)


def cycle(cfg, code, connect=ctl_up, send=None):
    return oc.run_once(cfg, run=curl(code), connect=connect, send=send or Sender([]))


def test_healthy_route_is_up_and_sends_nothing(tmp_path):
    cfg = make_config(tmp_path)
    send = Sender([])
    assert cycle(cfg, 406, send=send) == "up"
    assert send.bodies == []


def test_two_misses_with_control_up_alarm_once(tmp_path):
    cfg = make_config(tmp_path)
    send = Sender(["w1"])
    assert cycle(cfg, 502, send=send) == "miss"
    assert cycle(cfg, 502, send=send) == "down"
    assert cycle(cfg, 502, send=send) == "miss"
    assert len(send.bodies) == 1 and "DOWN" in send.bodies[0] and "want 406 got 502" in send.bodies[0]


def test_unreachable_route_reads_zero_and_counts(tmp_path):
    cfg = make_config(tmp_path, misses_to_alarm=1)
    send = Sender(["w1"])
    assert cycle(cfg, 0, send=send) == "down"
    assert "got 0" in send.bodies[0]


def test_control_down_is_offline_and_never_alarms(tmp_path):
    cfg = make_config(tmp_path, misses_to_alarm=1)
    send = Sender([])
    for _ in range(3):
        assert cycle(cfg, 0, connect=ctl_down, send=send) == "offline"
    assert send.bodies == []
    assert json.loads(Path(cfg["state_path"]).read_text()) == {"misses": 0, "down": False}


def test_back_after_down_sends_one_back(tmp_path):
    cfg = make_config(tmp_path, misses_to_alarm=1)
    send = Sender(["w1", "w2"])
    assert cycle(cfg, 502, send=send) == "down"
    assert cycle(cfg, 406, send=send) == "back"
    assert cycle(cfg, 406, send=send) == "up"
    assert "BACK" in send.bodies[1] and len(send.bodies) == 2


def test_unsent_down_is_retried_next_cycle(tmp_path):
    cfg = make_config(tmp_path, misses_to_alarm=1)
    send = Sender([None, "w2"])
    assert cycle(cfg, 502, send=send) == "down-unsent"
    assert cycle(cfg, 502, send=send) == "down"
    assert len(send.bodies) == 2


def test_unsent_back_keeps_down_and_retries(tmp_path):
    cfg = make_config(tmp_path, misses_to_alarm=1)
    send = Sender(["w1", None, "w3"])
    cycle(cfg, 502, send=send)
    assert cycle(cfg, 406, send=send) == "back-unsent"
    assert cycle(cfg, 406, send=send) == "back"


def test_parse_answer_reads_plain_and_wrapped_text():
    assert oc.parse_answer('{"whisper_id": "a"}') == {"whisper_id": "a"}
    assert oc.parse_answer(json.dumps({"result": json.dumps({"whisper_id": "b"})})) == {"whisper_id": "b"}
    assert oc.parse_answer("not json") == {}


def test_send_whisper_returns_the_dispatched_id_and_names_reply_to(tmp_path):
    cfg = make_config(tmp_path)
    seen = {}

    def run(argv, input=None, **kw):
        seen["argv"], seen["input"] = argv, input
        out = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [
            {"type": "text", "text": json.dumps({"status": "written", "whisper_id": "abc"})}]}})
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")
    assert oc.send_whisper(cfg, "hello", run=run) == "abc"
    call = json.loads(seen["input"].splitlines()[2])["params"]["arguments"]
    assert seen["argv"] == ["/py", "/srv.py"]
    assert call["type"] == "heartbeat-alert" and call["reply_to"] == "oc@n" and call["to"] == "obs@n"


def test_send_whisper_rejection_is_none(tmp_path):
    cfg = make_config(tmp_path)
    out = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [
        {"type": "text", "text": json.dumps({"status": "rejected", "error": "x"})}]}})
    assert oc.send_whisper(cfg, "hi", run=lambda a, **k: subprocess.CompletedProcess(a, 0, out, "")) is None


@pytest.mark.parametrize("bad", [{"routes": []}, {"routes": [{"url": "http://h/a", "code": 200}]},
                                 {"control": {"host": "", "port": 1}}, {"misses_to_alarm": 0}])
def test_bad_config_is_refused(tmp_path, bad):
    with pytest.raises(oc.ConfigError):
        make_config(tmp_path, **bad)



def route_config(tmp_path, code, **over):
    return make_config(tmp_path, routes=[{"url": "https://h.example/a", "code": code}], **over)


@pytest.mark.parametrize("answer", [405, 406])
def test_list_code_passes_on_each_member(tmp_path, answer):
    cfg = route_config(tmp_path, [405, 406])
    assert cycle(cfg, answer) == "up"


def test_list_code_fails_on_a_third_code_with_the_list_in_the_message(tmp_path):
    cfg = route_config(tmp_path, [405, 406], misses_to_alarm=1)
    send = Sender(["w1"])
    assert cycle(cfg, 502, send=send) == "down"
    assert "https://h.example/a want 405 or 406 got 502" in send.bodies[0]


def test_integer_code_keeps_its_exact_text(tmp_path):
    cfg = route_config(tmp_path, 406, misses_to_alarm=1)
    send = Sender(["w1"])
    assert cycle(cfg, 406, send=send) == "up"
    assert cycle(cfg, 502, send=send) == "down"
    assert "https://h.example/a want 406 got 502" in send.bodies[0]
    assert "want 406 or" not in send.bodies[0]


@pytest.mark.parametrize("bad", ["406", [], [405, "406"], [405, True], True, 406.0, None])
def test_bad_code_shape_is_refused_naming_the_route(tmp_path, bad):
    with pytest.raises(oc.ConfigError) as exc:
        route_config(tmp_path, bad)
    assert "https://h.example/a" in str(exc.value)
    assert "code must be an integer or a non-empty list of integers" in str(exc.value)


def test_wrong_status_counts_even_with_control_down(tmp_path):
    cfg = make_config(tmp_path, misses_to_alarm=1)
    send = Sender(["w1"])
    assert cycle(cfg, 502, connect=ctl_down, send=send) == "down"
    assert "got 502" in send.bodies[0]


@pytest.mark.parametrize("url", ["http://127.0.0.1:1/a", "http://localhost:1/a", "http://[::1]:1/a"])
def test_loopback_http_route_is_accepted(tmp_path, url):
    assert make_config(tmp_path, routes=[{"url": url, "code": 200}])["routes"][0]["url"] == url


@pytest.mark.parametrize("url", ["http://127.0.0.1.example/a", "http://127.0.0.1@h.example/a", "http://[::1/a", "ftp://localhost/a"])
def test_other_plain_urls_are_refused(tmp_path, url):
    with pytest.raises(oc.ConfigError):
        make_config(tmp_path, routes=[{"url": url, "code": 200}])


SLOW_SERVER = """
import json, select, sys, time
lines = [sys.stdin.readline() for _ in range(3)]
time.sleep(0.2)
if select.select([sys.stdin], [], [], 0)[0]:
    sys.exit(0)  # input ended: drop the call in progress
answer = {"type": "text", "text": json.dumps({"whisper_id": "held"})}
print(json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [answer]}}), flush=True)
sys.stdin.read()
"""


def test_send_whisper_holds_input_open_until_the_answer(tmp_path):
    server = tmp_path / "server.py"
    server.write_text(SLOW_SERVER)
    cfg = make_config(tmp_path, whisper_python=sys.executable, whisper_server=str(server))
    assert oc.send_whisper(cfg, "hello") == "held"


def test_a_silent_whisper_server_is_stopped_at_the_timeout():
    proc = oc.converse([sys.executable, "-c", "import time; time.sleep(60)"], input="x\n", timeout=0.5)
    assert proc.stdout == "" and proc.returncode != 0
