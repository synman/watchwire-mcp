#!/usr/bin/env python3
"""Outside check: tell from another node when the service host goes down and comes back.

Usage: outside_check.py --config PATH

One run per call; launchd or cron runs it on a schedule. Each run GETs every route in the config
with curl and compares the status code. A route that answers with any status was reached, so a wrong status is a miss.
When no failed route answers at all, a control probe (a TCP connect to a
host on the same network path that is not the watched host) decides the cause:
  - control fails: this node is offline. Log it, count nothing, send nothing.
  - control passes: a miss. After `misses_to_alarm` misses in a row, send one "down" whisper.
When every route passes again after a "down", send one "back" whisper.
Whispers go to `to` on this node, with replies to `reply_to` (an S2 whisper may not name its own recipient) through the local whisper server, never through the watched host.
State (misses, up or down) is kept in `state_path`. Exit 0 always unless the config is bad (2).
"""

import argparse
import datetime
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.parse

log = logging.getLogger("outside_check")
CURL_TIMEOUT = 10
CONTROL_TIMEOUT = 5
WHISPER_TIMEOUT = 60
LOOPBACK = ("127.0.0.1", "localhost", "::1")


class ConfigError(Exception):
    pass


def is_code(value):
    return type(value) is int


def valid_code(value):
    """A status code, or a non-empty list of them. A bool is not a code, though Python counts it as an int."""
    if isinstance(value, list):
        return bool(value) and all(is_code(c) for c in value)
    return is_code(value)


def accepts(want, got):
    return got in want if isinstance(want, list) else got == want


def want_text(want):
    return " or ".join(str(c) for c in want) if isinstance(want, list) else str(want)


def allowed_url(url):
    """https to any host, or plain http to this node's own loopback."""
    if not isinstance(url, str):
        return False
    if url.startswith("https://"):
        return True
    try:
        return url.startswith("http://") and urllib.parse.urlsplit(url).hostname in LOOPBACK
    except ValueError:
        return False


def load_config(path):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        raise ConfigError("cannot read config as JSON")
    need = ("routes", "control", "to", "from_addr", "reply_to", "whisper_python", "whisper_server", "state_path")
    missing = [key for key in need if key not in raw]
    if missing:
        raise ConfigError("config missing key(s): %s" % ", ".join(missing))
    routes = raw["routes"]
    if not isinstance(routes, list) or not routes or not all(
            isinstance(r, dict) and allowed_url(r.get("url"))
            for r in routes):
        raise ConfigError("routes must be a non-empty list of {url: https://... or loopback http://..., code: int or list of int}")
    for r in routes:
        if not valid_code(r.get("code")):
            raise ConfigError("route %s: code must be an integer or a non-empty list of integers" % r["url"])
    control = raw["control"]
    if not (isinstance(control, dict) and isinstance(control.get("host"), str) and control["host"]
            and isinstance(control.get("port"), int)):
        raise ConfigError("control must be {host: str, port: int}")
    misses = raw.get("misses_to_alarm", 2)
    if not isinstance(misses, int) or misses < 1:
        raise ConfigError("misses_to_alarm must be a positive integer")
    raw["misses_to_alarm"] = misses
    raw["label"] = raw.get("label", "service host")
    return raw


def route_code(url, run=subprocess.run):
    """The HTTP status curl reads, or 0 when curl cannot reach the URL."""
    try:
        proc = run(["/usr/bin/curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time",
                    str(CURL_TIMEOUT), url], capture_output=True, text=True, timeout=CURL_TIMEOUT + 5)
    except (OSError, subprocess.SubprocessError):
        return 0
    try:
        return int(proc.stdout.strip() or 0)
    except ValueError:
        return 0


def control_ok(host, port, connect=socket.create_connection):
    try:
        connect((host, port), timeout=CONTROL_TIMEOUT).close()
        return True
    except OSError:
        return False


def load_state(path):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            state = json.load(fh)
        return {"misses": int(state.get("misses", 0)), "down": bool(state.get("down", False))}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"misses": 0, "down": False}


def save_state(path, state):
    full = os.path.expanduser(path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    tmp = full + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, full)


def parse_answer(text):
    """The dispatch answer as a dict. The text is the answer JSON, or an envelope whose result holds it."""
    try:
        answer = json.loads(text)
    except (ValueError, TypeError):
        return {}
    if isinstance(answer, dict) and isinstance(answer.get("result"), str):
        try:
            answer = json.loads(answer["result"])
        except ValueError:
            return {}
    return answer if isinstance(answer, dict) else {}


def converse(argv, input=None, timeout=WHISPER_TIMEOUT, **_):
    """Like subprocess.run for a stdio server, with stdin held open until the answer to request 2 arrives.

    A server may drop a call still in progress when its input ends, so the answer is read first.
    """
    out = []
    with tempfile.TemporaryFile("w+") as err:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True)
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            proc.stdin.write(input)
            proc.stdin.flush()
            for line in proc.stdout:
                out.append(line)
                if parse_answer(line).get("id") == 2:
                    break
            proc.stdin.close()
            proc.wait()
        finally:
            timer.cancel()
            proc.kill()
            proc.stdout.close()
        err.seek(0)
        return subprocess.CompletedProcess(argv, proc.returncode, "".join(out), err.read())


def send_whisper(config, body, run=converse):
    """Dispatch one S2 heartbeat-alert through the local whisper server over stdio. Returns its id or None."""
    calls = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "outside-check", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "dispatch_text_whisper",
                    "arguments": {"to": config["to"], "body": body, "type": "heartbeat-alert",
                                  "from_addr": config["from_addr"], "reply_to": config["reply_to"],
                                  "new_conversation": True}}},
    ]
    stdin = "".join(json.dumps(call) + "\n" for call in calls)
    try:
        proc = run([config["whisper_python"], config["whisper_server"]], input=stdin,
                   capture_output=True, text=True, timeout=WHISPER_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        log.error("whisper send failed: %s", type(exc).__name__)
        return None
    for line in proc.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("id") != 2:
            continue
        for part in (msg.get("result") or {}).get("content", []):
            answer = parse_answer(part.get("text", "") if isinstance(part, dict) else "")
            if answer.get("whisper_id"):
                return answer["whisper_id"]
        log.error("whisper send answered without an id: %s", line[:300])
        return None
    log.error("whisper server gave no answer; stderr tail: %s", proc.stderr[-300:])
    return None


def now_text():
    return datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def run_once(config, run=subprocess.run, connect=socket.create_connection, send=None):
    """One cycle. Returns the verdict: up, back, back-unsent, miss, down, down-unsent or offline."""
    sender = send or (lambda body: send_whisper(config, body))
    state = load_state(config["state_path"])
    readings = [(r["url"], r["code"], route_code(r["url"], run=run)) for r in config["routes"]]
    bad = [(url, want, got) for url, want, got in readings if not accepts(want, got)]
    detail = "; ".join("%s want %s got %d" % (url, want_text(want), got) for url, want, got in bad)
    if not bad:
        verdict = "up"
        if state["down"]:
            verdict = "back"
            wid = sender("%s is BACK at %s: every route answers its expected code again." % (
                config["label"], now_text()))
            log.info("back whisper id=%s", wid)
            if wid is None:
                verdict = "back-unsent"
        # A "back" that could not be sent keeps the down state, so the next cycle sends it again.
        state = {"misses": 0, "down": state["down"] and verdict == "back-unsent"}
    elif (all(got == 0 for _, _, got in bad)
          and not control_ok(config["control"]["host"], config["control"]["port"], connect=connect)):
        verdict = "offline"
    else:
        state["misses"] += 1
        verdict = "miss"
        if state["misses"] >= config["misses_to_alarm"] and not state["down"]:
            verdict = "down"
            wid = sender("%s looks DOWN at %s: %d checks in a row failed while this node's control "
                         "probe passed. %s" % (config["label"], now_text(), state["misses"], detail))
            log.info("down whisper id=%s", wid)
            # An alarm that could not be sent is not recorded, so the next cycle sends it again.
            state["down"] = wid is not None
            if wid is None:
                verdict = "down-unsent"
    save_state(config["state_path"], state)
    log.info("cycle verdict=%s misses=%d down=%s %s", verdict, state["misses"], state["down"], detail)
    return verdict


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return 2
    run_once(config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
