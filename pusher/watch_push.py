#!/usr/bin/env python3
"""Process pusher for watchwire-mcp: check local processes and push the report to the service.

Usage:
  watch_push.py --config PATH [--once]
  watch_push.py --config PATH --once --dry-run --checks FILE

The check list comes from the service: each push answers with the node's list, and the next
cycle runs that list. Without --once the pusher loops: one cycle, sleep `interval` seconds, repeat.
--dry-run --checks FILE prints one line per check as `name true` or `name false` and makes no
network call.
"""

import argparse
import concurrent.futures
import glob
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.parse

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from watchwire_mcp.checks import (  # noqa: E402
    MAX_CHECKS, NAME_RE, bounded_search, real_path_protected, validate_check, validate_checks)
from watchwire_mcp.config import VERSION, take_secrets  # noqa: E402
from watchwire_mcp.log_switch import Switch  # noqa: E402
from watchwire_mcp.mcpcall import Client  # noqa: E402
from watchwire_mcp.select import parse_select, pick  # noqa: E402

log = logging.getLogger("watch_push")

RUN_TIMEOUT = 10
RETRY_SECONDS = 10
PS_ARGS = ["ps", "-axo", "pid=,command="]
LOG_TAIL = 65536
JSON_FILES = 20
JSON_MAX = 1048576  # bytes: a json_value file over this is not read
CHECK_WORKERS = 4  # checks run at once, so one that hangs for RUN_TIMEOUT does not hold up the rest


class ConfigError(Exception):
    pass


def load_config(path):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        raise ConfigError("cannot read config as JSON")
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    if "checks" in raw:
        raise ConfigError("checks now come from the service; remove checks from the config")
    for key in ("node", "url"):
        if key not in raw:
            raise ConfigError("config missing key: %s" % key)
    if not isinstance(raw["node"], str) or not raw["node"]:
        raise ConfigError("node must be a non-empty string")
    if not isinstance(raw["url"], str) or not raw["url"]:
        raise ConfigError("url must be a non-empty string")
    interval = raw.get("interval", 60)
    bad_checks = raw.get("bad_checks", 2)
    if not isinstance(interval, int) or interval <= 0:
        raise ConfigError("interval must be a positive integer")
    if not isinstance(bad_checks, int) or bad_checks <= 0:
        raise ConfigError("bad_checks must be a positive integer")
    probes = raw.get("probes", {})
    if not isinstance(probes, dict) or not all(valid_probe(name, argv) for name, argv in probes.items()):
        raise ConfigError("probes must map names to argv lists whose program is an absolute path")
    check_cache = raw.get("check_cache")
    if check_cache is not None and (not isinstance(check_cache, str) or not check_cache):
        raise ConfigError("check_cache must be a non-empty path")
    return {"node": raw["node"], "url": raw["url"], "interval": interval, "bad_checks": bad_checks,
            "probes": probes, "check_cache": check_cache}


def valid_probe(name, argv):
    return (isinstance(name, str) and re.fullmatch(NAME_RE, name) is not None
            and isinstance(argv, list) and 1 <= len(argv) <= 32
            and all(isinstance(part, str) and part for part in argv)
            and argv[0].startswith("/"))


def load_checks_file(path):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        raise ConfigError("cannot read checks as JSON")
    try:
        validate_checks(raw)
    except (ValueError, TypeError) as exc:
        raise ConfigError(str(exc))
    return raw


def tmux_session(session, run=None):
    runner = run or subprocess.run
    try:
        proc = runner(["tmux", "has-session", "-t", session], capture_output=True, timeout=RUN_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("%s failed %s", "tmux_session", type(exc).__name__)
        return False
    return proc.returncode == 0


def process(match, run=None, self_pid=None):
    runner = run or subprocess.run
    own_pid = os.getpid() if self_pid is None else self_pid
    try:
        proc = runner(PS_ARGS, capture_output=True, text=True, timeout=RUN_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("%s failed %s", "process", type(exc).__name__)
        return False
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        pid_text, _, command = line.strip().partition(" ")
        if not pid_text.isdigit() or int(pid_text) == own_pid:
            continue
        if command.startswith(" ".join(PS_ARGS)):
            continue
        if match in command:
            return True
    return False


def probe(argv, run=None):
    """True when the node-defined command exits 0 within RUN_TIMEOUT. No shell; any failure to run is False."""
    runner = run or subprocess.run
    try:
        proc = runner(argv, capture_output=True, timeout=RUN_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("%s failed %s", "probe", type(exc).__name__)
        return False
    return proc.returncode == 0


def heartbeat_file(path, max_age, now=None):
    clock = now or time.time
    if real_path_protected(path):
        log.warning("check path resolves to a protected location; not read")
        return False
    try:
        mtime = os.path.getmtime(os.path.expanduser(path))
    except OSError as exc:
        log.debug("%s skipped %s", "heartbeat_file", type(exc).__name__)
        return False
    return clock() - mtime <= max_age


def log_match(path, regex):
    """True when the last LOG_TAIL bytes of the file match regex. A missing file or bad regex is False.
    A path that resolves to a protected location is never read and is False, with a WARNING."""
    if real_path_protected(path):
        log.warning("check path resolves to a protected location; not read")
        return False
    try:
        with open(os.path.expanduser(path), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - LOG_TAIL))
            text = fh.read(LOG_TAIL).decode("utf-8", errors="replace")
    except OSError as exc:
        log.debug("%s skipped %s", "log_match", type(exc).__name__)
        return False
    return bounded_search(regex, text)[0]


def glob_state(path):
    """[newest mtime or None, count] over the glob's entries whose mtime reads."""
    mtimes = []
    for entry in sorted(glob.glob(os.path.expanduser(path))):
        if real_path_protected(entry, allow_kb_topic=True):
            continue
        try:
            mtimes.append(os.path.getmtime(entry))
        except OSError:
            continue
    return [max(mtimes) if mtimes else None, len(mtimes)]


def _last_record(path):
    """The JSON object on the last line of the file, or None. Only the last LOG_TAIL bytes are read."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - LOG_TAIL))
            lines = fh.read(LOG_TAIL).splitlines()
        record = json.loads(lines[-1]) if lines else None
    except (OSError, ValueError, RecursionError) as exc:
        log.debug("%s skipped %s", "_last_record", type(exc).__name__)
        return None
    return record if isinstance(record, dict) else None


def _same(a, b):
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def json_above(path, key, value, where=None):
    """True when key is above value in the newest usable file of the glob. A usable file ends with a JSON
    object that holds a number at key and equals every where pair, so a run still going, or one where
    leaves out, is passed over. Only the JSON_FILES newest files are read; none usable is False."""
    entries = []
    for entry in glob.glob(os.path.expanduser(path)):
        try:
            entries.append((os.path.getmtime(entry), entry))
        except OSError:
            continue
    for _, entry in sorted(entries, reverse=True)[:JSON_FILES]:
        if real_path_protected(entry, allow_timings=True):
            log.warning("check path resolves to a protected location; not read")
            continue
        record = _last_record(entry)
        if record is None:
            continue
        got = record.get(key)
        if isinstance(got, bool) or not isinstance(got, (int, float)):
            continue
        if all(name in record and _same(record[name], want) for name, want in (where or {}).items()):
            return got > value
    return False


def json_value(path, select, op, value=None):
    """True while the value picked from the JSON file at path satisfies op. The whole file is one JSON
    document. A protected path, a missing, unreadable, oversized or non-JSON file is False for every op.
    The value is found when select picks exactly one item that is not null; absent means nothing found
    or null."""
    if real_path_protected(path):
        log.warning("check path resolves to a protected location; not read")
        return False
    try:
        steps = parse_select(select)
        with open(os.path.expanduser(path), "rb") as fh:
            raw = fh.read(JSON_MAX + 1)
        if len(raw) > JSON_MAX:
            raise ValueError("file over JSON_MAX")
        document = json.loads(raw)
    except (OSError, ValueError, RecursionError) as exc:
        log.debug("%s skipped %s", "json_value", type(exc).__name__)
        return False
    values = pick(document, steps)
    if len(values) != 1 or values[0] is None:
        return op == "absent"
    found = values[0]
    if op == "present":
        return True
    if op == "absent":
        return False
    number = isinstance(found, (int, float)) and not isinstance(found, bool)
    if number and op == "above":
        return found > value
    if number and op == "below":
        return found < value
    if number or isinstance(found, (bool, str)):
        same = _same(found, value)
        if op == "equals":
            return same
        if op == "differs":
            return not same
    return False


def changed(name, path, baselines):
    """True while the glob's state equals the baseline. No baseline, or one for another path, takes a new one."""
    current = glob_state(path)
    base = baselines.get(name)
    if base is None or base["path"] != path:
        baselines[name] = {"path": path, "state": current}
        return True
    return current == base["state"]


def run_check(check, run=None, now=None, self_pid=None, baselines=None, probes=None):
    kind = check["kind"]
    if kind == "tmux_session":
        return tmux_session(check["session"], run=run)
    if kind == "process":
        return process(check["match"], run=run, self_pid=self_pid)
    if kind == "log_match":
        return log_match(check["path"], check["regex"])
    if kind == "json_above":
        return json_above(check["path"], check["key"], check["value"], check.get("where"))
    if kind == "json_value":
        return json_value(check["path"], check["select"], check["op"], check.get("value"))
    if kind == "changed":
        return changed(check["name"], check["path"], {} if baselines is None else baselines)
    if kind == "probe":
        argv = (probes or {}).get(check["probe"])
        if argv is None:
            return False
        return probe(argv, run=run)
    return heartbeat_file(check["path"], check["max_age"], now=now)


def run_checks(checks, **kwargs):
    """Name -> result for every check, CHECK_WORKERS at a time."""
    with concurrent.futures.ThreadPoolExecutor(CHECK_WORKERS) as pool:
        return dict(zip([check["name"] for check in checks],
                        pool.map(lambda check: run_check(check, **kwargs), checks)))


def debounce(fails, name, ok, bad_checks, settled=None):
    """True unless the name has failed bad_checks checks in a row.

    With a settled set: a name is settled once this process has seen it pass. A failing name under
    bad_checks returns True if settled, else None (pending: left out of the report)."""
    if ok:
        fails[name] = 0
        if settled is not None:
            settled.add(name)
        return True
    fails[name] = fails.get(name, 0) + 1
    if settled is None:
        return fails[name] < bad_checks
    if fails[name] >= bad_checks:
        return False
    if name in settled:
        return True
    return None


def allow_direct_mcp_host(url):
    host = urllib.parse.urlsplit(url).hostname
    if not host:
        return
    for key in ("NO_PROXY", "no_proxy"):
        hosts = [part.strip() for part in os.environ.get(key, "").split(",") if part.strip()]
        if host not in hosts:
            hosts.append(host)
        os.environ[key] = ",".join(hosts)


def push(node, url, report, client_factory=None):
    """The service's answer on success, None on any failure."""
    allow_direct_mcp_host(url)
    factory = client_factory or Client
    try:
        client = factory(url)
        return client.call("watch_report", {"node": node, "report": report, "confirmed": True})
    except Exception as exc:
        log.warning("push failed: %s", type(exc).__name__)
        return None


def accept_checks(items):
    """The checks the next cycle runs, plus the count of items with no usable name.

    A valid check is runnable. An item that is not valid but has a name matching NAME_RE is kept as
    a bare name: the service asked for it, this pusher cannot run it, and run_cycle reports it false.
    """
    accepted = {}
    skipped = 0
    for item in items:
        try:
            validate_check(item)
        except (ValueError, TypeError) as exc:
            name = item.get("name") if isinstance(item, dict) else None
            log.warning("check refused, reported false: %s", exc)
            if isinstance(name, str) and re.fullmatch(NAME_RE, name):
                accepted.setdefault(name, {"name": name})
            else:
                skipped += 1
            continue
        accepted.setdefault(item["name"], item)
    names = sorted(accepted)[:MAX_CHECKS]
    return [accepted[name] for name in names], skipped


def next_checks(answer, old):
    """The list the service answered with, or the old list when the answer carries no list."""
    items = answer.get("checks") if isinstance(answer, dict) else None
    if not isinstance(items, list):
        log.warning("bad check list from service")
        return old
    checks, skipped = accept_checks(items)
    if skipped:
        log.warning("skipped %d check items with no usable name", skipped)
    return checks


def new_state(checks=None):
    """A pusher starts with the cached list when it has one, else none: its first push brings the list."""
    return {"checks": list(checks or []), "fails": {}, "baselines": {}, "pushed": False, "settled": set()}


def load_cached_checks(path):
    """The check list saved by the last successful push, or [] when there is none or it does not read."""
    if not path:
        return []
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            items = json.load(fh)
    except (OSError, ValueError) as exc:
        log.debug("%s skipped %s", "load_cached_checks", type(exc).__name__)
        return []
    if not isinstance(items, list):
        return []
    checks, _ = accept_checks(items)
    return checks


def save_checks(path, checks):
    """Write the list atomically; a failed write is logged and never stops the pusher."""
    full = os.path.expanduser(path)
    try:
        os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
        tmp = full + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(checks, fh)
        os.replace(tmp, full)
    except OSError as exc:
        log.warning("check cache write failed: %s", type(exc).__name__)


def next_delay(config, state):
    """Retry fast until the first push of this run lands, then wait the interval."""
    return config["interval"] if state.get("pushed") else min(RETRY_SECONDS, config["interval"])


def run_cycle(config, state, run=None, now=None, self_pid=None, client_factory=None):
    """One cycle over state["checks"] and state["fails"]; then take the list from the push answer."""
    checks = state["checks"]
    fails = state["fails"]
    baselines = state.setdefault("baselines", {})
    settled = state.setdefault("settled", set())
    report = {}
    results = run_checks([check for check in checks if "kind" in check], run=run, now=now, self_pid=self_pid,
                         baselines=baselines, probes=config.get("probes", {}))
    for check in checks:
        name = check["name"]
        if "kind" not in check:
            report[name] = False
            continue
        ok = results[name]
        # Debounce holds a failing check at its healthy value. A log_match, json_above or json_value is
        # healthy at False, so holding it at True would report a match that is not there; it is reported as read.
        if check["kind"] in ("log_match", "json_above", "json_value"):
            report[name] = ok
        else:
            verdict = debounce(fails, name, ok, config["bad_checks"], settled=settled)
            if verdict is not None:
                report[name] = verdict
    answer = push(config["node"], config["url"], report, client_factory=client_factory)
    pushed = answer is not None
    true_count = sum(1 for value in report.values() if value)
    log.info("cycle node=%s checks=%d true=%d false=%d pushed=%s", config["node"], len(report),
             true_count, len(report) - true_count, pushed)
    if pushed:
        new_checks = next_checks(answer, checks)
        if len(new_checks) != len(checks):
            log.info("checks changed: now %d", len(new_checks))
        state["checks"] = new_checks
        state["pushed"] = True
        if config.get("check_cache"):
            save_checks(config["check_cache"], new_checks)
        kept = {check["name"] for check in new_checks}
        for name in list(fails):
            if name not in kept:
                del fails[name]
        for name in list(baselines):
            if name not in kept:
                del baselines[name]
        settled.intersection_update(kept)
    return report


def dry_run(checks, run=None, now=None, self_pid=None, probes=None):
    for check in checks:
        ok = run_check(check, run=run, now=now, self_pid=self_pid, probes=probes)
        print("%s %s" % (check["name"], "true" if ok else "false"))


def usage_error(message):
    log.error("config error: %s", message)
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description="Push local process checks to watchwire-mcp.")
    parser.add_argument("--config", required=True, help="pusher config JSON")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="print results, no network call")
    parser.add_argument("--checks", help="with --dry-run: JSON list of check objects to test")
    args = parser.parse_args(argv)
    take_secrets()
    # Its own switch: WATCHWIRE_PUSH_LOG_LEVEL and WATCHWIRE_PUSH_LOG_SWITCH, default watchwire-push.
    Switch("WATCHWIRE_PUSH", package="watch_push").start()
    log.info("start version=%s", VERSION)
    if args.dry_run and args.checks is None:
        return usage_error("--dry-run needs --checks FILE")
    if args.checks is not None and not args.dry_run:
        return usage_error("--checks needs --dry-run")
    try:
        config = load_config(args.config)
        checks = load_checks_file(args.checks) if args.dry_run else None
    except ConfigError as exc:
        log.error("config error: %s", exc)
        return 2
    log.debug("config loaded probes=%d", len(config["probes"]))
    if args.dry_run:
        dry_run(checks, probes=config["probes"])
        return 0
    cached = load_cached_checks(config["check_cache"])
    if cached:
        log.info("loaded %d cached checks", len(cached))
    state = new_state(cached)
    while True:
        run_cycle(config, state)
        if args.once:
            return 0
        time.sleep(next_delay(config, state))


if __name__ == "__main__":
    sys.exit(main())
