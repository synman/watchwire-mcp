#!/usr/bin/env python3
"""Host probes for the pusher's `probe` checks. Stdlib only, Python 3.10+.

Usage: python3 pusher/probes/host_probes.py SUBCOMMAND [ARGS]

Subcommands:
  uptime-over SECONDS                      healthy when uptime is over SECONDS
  last-boot-clean                          healthy when the previous boot reached a shutdown target
  kernel-log-absent REGEX                  healthy when no kernel log line this boot matches REGEX
  file-match-count-at-most PATH REGEX MAX  healthy when PATH has at most MAX lines matching REGEX
  no-failed-units                          healthy when systemd lists no failed unit
  containers-healthy                       healthy when no always/unless-stopped container is down
                                           and no running container is unhealthy; one exited
                                           with code 0, 137 or 143 was stopped on purpose,
                                           and prints `stopped-by-hand NAME exit CODE` but still exits 0
  containers-running-at-least N            healthy when N or more containers are running
  no-failed-user-units-matching REGEX      healthy when no failed systemd --user unit name matches REGEX
  user-units-active UNIT [UNIT ...]        healthy when every named systemd --user unit is active
  glob-count-at-least GLOB N               healthy when GLOB matches N or more paths
  http-status URL CODE                     healthy when a GET of URL, sent with no proxy, answers CODE
  ingress-status HOST PATH CODE CAFILE     healthy when a GET of https://HOST/PATH sent to this host's own
                                           port 443 (localhost, SNI HOST, verified against CAFILE) answers CODE
  process-not-stuck NAME QUIET_SECONDS STATE_PATH
                                           healthy when no process named NAME has gone QUIET_SECONDS
                                           without reading while its CPU time grew; keeps per-pid
                                           readings in STATE_PATH between runs. Never signals a process.

Exit: 0 healthy, 1 unhealthy, 2 usage error or a read that failed. A journal read with no lines is a
failed read, and a missing PATH is a failed read.
"""

import glob
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

TIMEOUT = 8
UPTIME_PATH = "/proc/uptime"
PROC_ROOT = "/proc"
BUSY_SHARE = 0.5
STATE_KEYS = ("start", "rchar", "since", "cpu")
PID_DIR = re.compile(r"[0-9]+")
HEALTHY, UNHEALTHY, FAILED = 0, 1, 2
LAST_BOOT_CLEAN = re.compile(r"Reached target .*(Shutdown|Final)|systemd-shutdown")
INSPECT_FORMAT = (
    "{{.Name}}|{{.State.Status}}|{{.HostConfig.RestartPolicy.Name}}|"
    "{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.State.ExitCode}}"
)
RESTART_KEEPS_UP = {"always", "unless-stopped"}
INTENDED_STOP_CODES = {"0", "137", "143"}
ARG_COUNTS = {
    "uptime-over": 1,
    "last-boot-clean": 0,
    "kernel-log-absent": 1,
    "file-match-count-at-most": 3,
    "no-failed-units": 0,
    "containers-healthy": 0,
    "process-not-stuck": 3,
    "containers-running-at-least": 1,
    "no-failed-user-units-matching": 1,
    "user-units-active": None,
    "glob-count-at-least": 2,
    "http-status": 2,
    "ingress-status": 4,
}
INGRESS_PORT = 443


class UsageError(Exception):
    pass


class ReadFailed(Exception):
    pass


def _run(run, argv):
    try:
        proc = run(argv, capture_output=True, text=True, timeout=TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ReadFailed(f"{argv[0]} did not run: {exc}") from exc
    if proc.returncode != 0:
        raise ReadFailed(f"{argv[0]} exited {proc.returncode}")
    return proc.stdout


def _count(text, label):
    try:
        value = int(text)
    except ValueError as exc:
        raise UsageError(f"{label} must be an integer") from exc
    if value < 0:
        raise UsageError(f"{label} must be 0 or more")
    return value


def _regex(text):
    try:
        return re.compile(text)
    except re.error as exc:
        raise UsageError(f"REGEX does not compile: {exc}") from exc


def _read_uptime(uptime_path):
    try:
        with open(uptime_path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise ReadFailed(f"cannot read {uptime_path}: {exc}") from exc
    try:
        return float(text.split()[0])
    except (IndexError, ValueError) as exc:
        raise ReadFailed(f"no uptime in {uptime_path}") from exc


def uptime_over(seconds, uptime_path):
    limit = _count(seconds, "SECONDS")
    uptime = _read_uptime(uptime_path)
    return HEALTHY if uptime > limit else UNHEALTHY


def _journal(run, argv):
    out = _run(run, argv)
    if not out.strip():
        # A user outside systemd-journal or adm sees only its own journal and gets no system lines.
        raise ReadFailed(f"{' '.join(argv)} returned no lines; check the user can read the system journal")
    return out


def last_boot_clean(run):
    out = _journal(run, ["journalctl", "-b", "-1", "-n", "80", "--no-pager", "-o", "cat"])
    return HEALTHY if LAST_BOOT_CLEAN.search(out) else UNHEALTHY


def kernel_log_absent(regex, run):
    pattern = _regex(regex)
    out = _journal(run, ["journalctl", "-k", "-b", "--no-pager", "-o", "cat"])
    return UNHEALTHY if any(pattern.search(line) for line in out.splitlines()) else HEALTHY


def file_match_count_at_most(path, regex, maximum):
    pattern = _regex(regex)
    limit = _count(maximum, "MAX")
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            matches = sum(1 for line in handle if pattern.search(line))
    except OSError as exc:
        raise ReadFailed(f"cannot read {path}: {exc}") from exc
    return HEALTHY if matches <= limit else UNHEALTHY


def no_failed_units(run):
    out = _run(run, ["systemctl", "--failed", "--plain", "--no-legend"])
    return UNHEALTHY if any(line.strip() for line in out.splitlines()) else HEALTHY


def containers_healthy(run, out_lines):
    ids = _run(run, ["docker", "ps", "-aq"]).split()
    if not ids:
        return HEALTHY
    inspected = _run(run, ["docker", "inspect", "--format", INSPECT_FORMAT, *ids])
    offending = []
    stopped_by_hand = []
    for line in inspected.splitlines():
        parts = [part.strip() for part in line.split("|")]
        name = parts[0]
        status = parts[1] if len(parts) > 1 else ""
        policy = parts[2] if len(parts) > 2 else ""
        health = parts[3] if len(parts) > 3 else ""
        code = parts[4] if len(parts) > 4 else ""
        # An exit with code 0, 137 or 143 is a stop by hand (docker stop sends SIGTERM or SIGKILL), not a crash.
        intended_stop = status == "exited" and code in INTENDED_STOP_CODES
        down = policy in RESTART_KEEPS_UP and status != "running" and not intended_stop
        # A stopped container keeps its last health status, so health counts only while it runs.
        if down or (status == "running" and health == "unhealthy"):
            offending.append(name)
        if policy in RESTART_KEEPS_UP and intended_stop:
            stopped_by_hand.append(f"stopped-by-hand {name} exit {code}")
    for name in offending:
        out_lines.append(name)
    out_lines.extend(stopped_by_hand)
    return UNHEALTHY if offending else HEALTHY


def containers_running_at_least(minimum, run):
    limit = _count(minimum, "N")
    running = _run(run, ["docker", "ps", "-q"]).split()
    return HEALTHY if len(running) >= limit else UNHEALTHY


def no_failed_user_units_matching(regex, run):
    pattern = _regex(regex)
    out = _run(run, ["systemctl", "--user", "--failed", "--plain", "--no-legend"])
    names = [line.split()[0] for line in out.splitlines() if line.strip()]
    return UNHEALTHY if any(pattern.search(name) for name in names) else HEALTHY


def user_units_active(units, run):
    """`systemctl is-active a b` exits 0 when any one is active, so each unit's own state is read."""
    out = _run(run, ["systemctl", "--user", "show", "--property=ActiveState", "--value", "--", *units])
    states = out.split()
    if len(states) != len(units):
        raise ReadFailed("systemctl gave %d states for %d units" % (len(states), len(units)))
    return HEALTHY if all(state == "active" for state in states) else UNHEALTHY


def glob_count_at_least(pattern, minimum):
    limit = _count(minimum, "N")
    return HEALTHY if len(glob.glob(pattern)) >= limit else UNHEALTHY


def _expected_code(text):
    code = _count(text, "CODE")
    if not 100 <= code <= 599:
        raise UsageError("CODE must be an HTTP status from 100 to 599")
    return code


def http_status(url, expected, opener=None):
    code = _expected_code(expected)
    if not url.startswith(("http://", "https://")):
        raise UsageError("URL must start with http:// or https://")
    open_url = opener or urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    try:
        with open_url(url, timeout=TIMEOUT) as response:
            got = response.status
    except urllib.error.HTTPError as exc:
        got = exc.code
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ReadFailed(f"GET {url} failed: {exc}") from exc
    return HEALTHY if got == code else UNHEALTHY


def ingress_status(host, path, expected, cafile, connect=None):
    code = _expected_code(expected)
    if not path.startswith("/"):
        raise UsageError("PATH must start with /")
    try:
        context = ssl.create_default_context(cafile=cafile)
    except (OSError, ssl.SSLError) as exc:
        raise ReadFailed(f"cannot load CAFILE {cafile}: {exc}") from exc
    conn = http.client.HTTPSConnection(host, INGRESS_PORT, context=context, timeout=TIMEOUT)
    # Connect to this host's own ingress, keeping HOST for SNI, certificate check and the Host header.
    conn._create_connection = connect or (
        lambda _addr, timeout=TIMEOUT, source_address=None: socket.create_connection(
            ("localhost", INGRESS_PORT), timeout, source_address))
    try:
        conn.request("GET", path)
        got = conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        raise ReadFailed(f"GET https://{host}{path} via localhost failed: {exc}") from exc
    finally:
        conn.close()
    return HEALTHY if got == code else UNHEALTHY


class _Vanished(Exception):
    pass


def _read_proc(path):
    try:
        with open(path, "rb") as handle:
            return handle.read().decode("utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError) as exc:
        raise _Vanished from exc
    except OSError as exc:
        raise ReadFailed(f"cannot read {path}: {exc}") from exc


def _parse_stat(text, path):
    try:
        fields = text[text.rindex(")") + 1:].split()
        return int(fields[11]) + int(fields[12]), int(fields[19])
    except (ValueError, IndexError) as exc:
        raise ReadFailed(f"cannot parse {path}") from exc


def _parse_rchar(text, path):
    for line in text.splitlines():
        if line.startswith("rchar:"):
            try:
                return int(line.split(":", 1)[1])
            except ValueError as exc:
                raise ReadFailed(f"cannot parse rchar in {path}") from exc
    raise ReadFailed(f"no rchar in {path}")


def _input_path(cmdline):
    parts = cmdline.split("\0")
    if "-i" in parts:
        index = parts.index("-i")
        if index + 1 < len(parts) and parts[index + 1]:
            return parts[index + 1]
    return "-"


def _matching_readings(proc_root, name):
    try:
        entries = os.listdir(proc_root)
    except OSError as exc:
        raise ReadFailed(f"cannot list {proc_root}: {exc}") from exc
    readings = {}
    for entry in entries:
        if not PID_DIR.fullmatch(entry):
            continue
        base = os.path.join(proc_root, entry)
        try:
            if _read_proc(os.path.join(base, "comm")).strip() != name:
                continue
            stat_text = _read_proc(os.path.join(base, "stat"))
            io_text = _read_proc(os.path.join(base, "io"))
            cmdline = _read_proc(os.path.join(base, "cmdline"))
        except _Vanished:
            continue
        cpu_ticks, start = _parse_stat(stat_text, base)
        readings[int(entry)] = {
            "start": start,
            "rchar": _parse_rchar(io_text, base),
            "cpu": cpu_ticks,
            "input": _input_path(cmdline),
        }
    return readings


def _entry_ok(entry):
    return (
        all(key in entry for key in STATE_KEYS)
        and all(isinstance(entry[key], int) for key in ("start", "rchar", "cpu"))
        and isinstance(entry["since"], (int, float))
    )


def _load_state(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ReadFailed(f"cannot read state {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict) and all(isinstance(v, dict) and _entry_ok(v) for v in data.values()):
        return data
    print("host_probes: state reset", file=sys.stderr)
    return {}


def _write_state(path, state):
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(tmp, path)
    except OSError as exc:
        raise ReadFailed(f"cannot write state {path}: {exc}") from exc


def _fresh_entry(reading, now):
    return {"start": reading["start"], "rchar": reading["rchar"], "since": now, "cpu": reading["cpu"]}


def process_not_stuck(name, quiet_text, state_path, proc_root, clock, ticks_per_second, uptime_path, out_lines):
    quiet = _count(quiet_text, "QUIET_SECONDS")
    if quiet < 1:
        raise UsageError("QUIET_SECONDS must be 1 or more")
    tps = os.sysconf("SC_CLK_TCK") if ticks_per_second is None else ticks_per_second
    old = _load_state(state_path)
    now = clock()
    fresh = {}
    stuck = []
    for pid, reading in _matching_readings(proc_root, name).items():
        key = str(pid)
        prev = old.get(key)
        if prev is None or prev["start"] != reading["start"] or prev["rchar"] != reading["rchar"]:
            fresh[key] = _fresh_entry(reading, now)
            continue
        fresh[key] = prev
        span = now - prev["since"]
        if span >= quiet and (reading["cpu"] - prev["cpu"]) / tps >= BUSY_SHARE * span:
            stuck.append((pid, reading, prev))
    uptime = _read_uptime(uptime_path) if stuck else 0.0
    for pid, reading, prev in stuck:
        age = int(uptime - reading["start"] / tps)
        cpu = int(reading["cpu"] / tps)
        quiet_for = int(now - prev["since"])
        out_lines.append(f"pid={pid} age={age}s cpu={cpu}s quiet={quiet_for}s input={reading['input']}")
    _write_state(state_path, fresh)
    return UNHEALTHY if stuck else HEALTHY


def main(argv=None, run=subprocess.run, uptime_path=UPTIME_PATH, proc_root=PROC_ROOT,
         clock=time.time, ticks_per_second=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        return HEALTHY
    if not args or args[0] not in ARG_COUNTS:
        print("usage: host_probes.py SUBCOMMAND [ARGS] (see --help)", file=sys.stderr)
        return FAILED
    command, params = args[0], args[1:]
    if ARG_COUNTS[command] is None and not params:
        print(f"usage: host_probes.py {command} takes 1 or more arguments", file=sys.stderr)
        return FAILED
    if ARG_COUNTS[command] is not None and len(params) != ARG_COUNTS[command]:
        print(f"usage: host_probes.py {command} takes {ARG_COUNTS[command]} argument(s)", file=sys.stderr)
        return FAILED
    try:
        if command == "uptime-over":
            return uptime_over(params[0], uptime_path)
        if command == "last-boot-clean":
            return last_boot_clean(run)
        if command == "kernel-log-absent":
            return kernel_log_absent(params[0], run)
        if command == "file-match-count-at-most":
            return file_match_count_at_most(*params)
        if command == "no-failed-units":
            return no_failed_units(run)
        if command == "containers-running-at-least":
            return containers_running_at_least(params[0], run)
        if command == "no-failed-user-units-matching":
            return no_failed_user_units_matching(params[0], run)
        if command == "user-units-active":
            return user_units_active(params, run)
        if command == "glob-count-at-least":
            return glob_count_at_least(*params)
        if command == "http-status":
            return http_status(*params)
        if command == "ingress-status":
            return ingress_status(*params)
        if command == "process-not-stuck":
            found = []
            code = process_not_stuck(*params, proc_root, clock, ticks_per_second, uptime_path, found)
            for line in found:
                print(line)
            return code
        found = []
        code = containers_healthy(run, found)
        for name in found:
            print(name)
        return code
    except UsageError as exc:
        print(f"host_probes: {exc}", file=sys.stderr)
        return FAILED
    except ReadFailed as exc:
        print(f"host_probes: {exc}", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
