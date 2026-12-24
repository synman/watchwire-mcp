#!/usr/bin/env python3
"""Account probes for the pusher's `probe` checks, reading claude-swap (`cswap`). Stdlib only, Python 3.10+.

Usage: python3 pusher/probes/account_probes.py SUBCOMMAND [ARGS] [--cswap PATH] [--line N] [--weekly-line N]
       [--models TEXT] [--max-age SECONDS]

  on-account N                          healthy when account N is the active account
  ready N                               healthy when account N is enabled with fresh usage under every line
                                        that counts
  return-on-time N MINUTES STATE_PATH   healthy unless account N stayed ready and unactivated over MINUTES
  capacity                              healthy when at least one enabled, fresh account is ready
  healthy DAYS                          unhealthy when an enabled account's usage status is not ok or its login
                                        expires within DAYS
  will-last [SCOPED_NAME]               unhealthy when the active account's weekly (or named scoped) window
                                        will not last to its reset

Exit: 0 healthy, 1 unhealthy, 2 usage error or failed read; one reason line on stdout, accounts named by number.
An account the switcher holds out of rotation (its row says "disabled") is never ready and never counted.
--line defaults to the account's own threshold when its row carries one, else to autoswitch.threshold.
--weekly-line defaults to autoswitch.weeklyThreshold, and to the 5 hour line when that is unset. --models names
the per-model scoped rows that count against the weekly line, comma separated, or "all"; it defaults to the
autoswitch.model setting. --max-age defaults to 1800 seconds.
"""

import datetime
import json
import math
import os
import shutil
import subprocess
import sys
import time

TIMEOUT = 20
DEFAULT_MAX_AGE = 1800
HEALTHY, UNHEALTHY, FAILED = 0, 1, 2
UTC = datetime.timezone.utc
ARG_COUNTS = {"on-account": (1, 1), "ready": (1, 1), "return-on-time": (3, 3), "capacity": (0, 0),
              "healthy": (1, 1), "will-last": (0, 1)}
OPTIONS = {"--cswap": "cswap", "--line": "line", "--weekly-line": "weekly_line", "--models": "models",
           "--max-age": "max_age"}


class UsageError(Exception):
    pass


class ReadFailed(Exception):
    pass


def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number(text, label, low, high=math.inf):
    try:
        value = float(text)
    except ValueError as exc:
        raise UsageError(f"{label} must be a number") from exc
    if not math.isfinite(value) or not low <= value <= high:
        raise UsageError(f"{label} is out of range")
    return value


def _count(text, label):
    try:
        value = int(text)
    except ValueError as exc:
        raise UsageError(f"{label} must be a whole number") from exc
    if value < 1:
        raise UsageError(f"{label} must be 1 or more")
    return value


def _split(args):
    opts, words, rest = {}, [], list(args)
    while rest:
        arg = rest.pop(0)
        if arg in OPTIONS:
            if not rest:
                raise UsageError(f"{arg} needs a value")
            opts[OPTIONS[arg]] = rest.pop(0)
        elif arg.startswith("--"):
            raise UsageError(f"unknown option {arg}")
        else:
            words.append(arg)
    return opts, words


def _run(run, argv):
    try:
        proc = run(argv, capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise ReadFailed("read failed: cswap timed out") from exc
    except OSError as exc:
        raise ReadFailed("read failed: cswap did not run") from exc
    if proc.returncode != 0:
        raise ReadFailed(f"read failed: cswap exited {proc.returncode}")
    return proc.stdout


def _list(run, cswap):
    try:
        data = json.loads(_run(run, [cswap, "list", "--json"]))
    except ValueError as exc:
        raise ReadFailed("read failed: output is not JSON") from exc
    if not isinstance(data, dict) or not _is_num(data.get("schemaVersion")) or data["schemaVersion"] != 1:
        raise ReadFailed("read failed: not a schemaVersion 1 answer")
    if not isinstance(data.get("accounts"), list):
        raise ReadFailed("read failed: accounts is not a list")
    for account in data["accounts"]:
        if not isinstance(account, dict):
            raise ReadFailed("read failed: an account is not an object")
        if not isinstance(account.get("disabled", False), bool):
            raise ReadFailed("read failed: disabled is not true or false")
        if "threshold" in account and not _is_num(account["threshold"]):
            raise ReadFailed("read failed: an account threshold is not a number")
        usage = account.get("usage")
        if isinstance(usage, dict):
            scoped = usage.get("scoped") or []
            if not isinstance(scoped, list):
                raise ReadFailed("read failed: scoped is not a list")
            rows = [row for row in (usage.get("fiveHour"), usage.get("sevenDay")) if row is not None]
            if any(not isinstance(row, dict) or not _is_num(row.get("pct")) for row in rows + scoped):
                raise ReadFailed("read failed: a usage row has no numeric pct")
    return data


def _active(data):
    value = data.get("activeAccountNumber")
    if value is None or _is_num(value):
        return value
    raise ReadFailed("read failed: activeAccountNumber is not a number")


def _find(accounts, number):
    for account in accounts:
        if account.get("number") == number:
            return account
    raise ReadFailed(f"account {number} is not listed")


def _fresh(account, max_age):
    age = account.get("usageAgeSeconds")
    return _is_num(age) and age <= max_age and isinstance(account.get("usage"), dict)


def _disabled(account):
    return account.get("disabled") is True


def _ready(account, lines):
    # The engine's own rule: an account's threshold replaces the global one, and with no weekly line set that
    # line holds for every window.
    line, default, weekly, models = lines
    if line is None:
        line = account.get("threshold", default)
    if weekly is None:
        weekly = line
    usage = account["usage"]
    five, seven = usage.get("fiveHour"), usage.get("sevenDay")
    counted = [row for row in usage.get("scoped") or []
               if "all" in models or str(row.get("name")).casefold() in models]
    return (account.get("usageStatus") == "ok"
            and (five is None or five["pct"] < line)
            and (seven is None or seven["pct"] < weekly)
            and all(row["pct"] < weekly for row in counted))


def _config_number(text):
    try:
        value = float(text.strip())
    except ValueError as exc:
        raise ReadFailed("read failed: a threshold setting is not a number") from exc
    if not math.isfinite(value):
        raise ReadFailed("read failed: a threshold setting is not a number")
    return value


def _model_set(text):
    text = text.strip()
    if text in ("", "(none)"):
        return frozenset()
    return frozenset(item.strip().casefold() for item in text.split(",") if item.strip())


def _lines(run, cswap, given):
    """(line, default, weekly, models): line is the --line value or None, default is autoswitch.threshold for an
    account with no threshold of its own, and weekly is None when no weekly line is set."""
    default = None
    if "line" not in given:
        default = _config_number(_run(run, [cswap, "config", "get", "autoswitch.threshold"]))
    if "weekly_line" in given:
        weekly = given["weekly_line"]
    else:
        text = _run(run, [cswap, "config", "get", "autoswitch.weeklyThreshold"]).strip()
        weekly = None if text in ("", "(none)") else _config_number(text)
    if "models" in given:
        models = _model_set(given["models"])
    else:
        models = _model_set(_run(run, [cswap, "config", "get", "autoswitch.model"]))
    return given.get("line"), default, weekly, models


def _read_stamp(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data["since"] if isinstance(data, dict) and _is_num(data.get("since")) else None


def _write_stamp(path, since):
    tmp = f"{path}.tmp"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
            json.dump({"since": since}, handle)
        os.replace(tmp, path)
    except OSError as exc:
        raise ReadFailed("read failed: cannot write the stamp") from exc


def _clear_stamp(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ReadFailed("read failed: cannot remove the stamp") from exc


def on_account(data, number):
    _find(data["accounts"], number)
    if _active(data) == number:
        return HEALTHY, f"account {number} is active"
    return UNHEALTHY, f"account {number} is not active"


def ready(data, run, cswap, given, max_age, number):
    account = _find(data["accounts"], number)
    if _disabled(account):
        return UNHEALTHY, f"account {number} is disabled"
    if not _fresh(account, max_age):
        raise ReadFailed(f"read failed: account {number} usage is not fresh")
    if _ready(account, _lines(run, cswap, given)):
        return HEALTHY, f"account {number} is ready"
    return UNHEALTHY, f"account {number} is not ready"


def return_on_time(data, run, cswap, given, max_age, number, minutes, path, clock):
    account = _find(data["accounts"], number)
    if _disabled(account):
        # The engine never returns to a slot held out of rotation, so there is no return to time.
        _clear_stamp(path)
        return HEALTHY, f"account {number} is disabled"
    if not _fresh(account, max_age):
        raise ReadFailed(f"read failed: account {number} usage is not fresh")
    if _active(data) == number:
        _clear_stamp(path)
        return HEALTHY, f"account {number} is active"
    if not _ready(account, _lines(run, cswap, given)):
        _clear_stamp(path)
        return HEALTHY, f"account {number} is not ready"
    now = clock()
    since = _read_stamp(path)
    if since is None:
        _write_stamp(path, now)
        return HEALTHY, f"account {number} is ready and waiting to be made active"
    if now - since <= minutes * 60:
        return HEALTHY, f"account {number} has been ready for {minutes:g} minutes or less"
    return UNHEALTHY, f"account {number} has been ready for over {minutes:g} minutes and is not active"


def capacity(data, run, cswap, given, max_age):
    accounts = data["accounts"]
    if not accounts:
        raise ReadFailed("read failed: no accounts listed")
    lines = _lines(run, cswap, given)
    enabled = [account for account in accounts if not _disabled(account)]
    fresh = [account for account in enabled if _fresh(account, max_age)]
    for account in fresh:
        if _ready(account, lines):
            return HEALTHY, f"account {account.get('number')} is ready"
    if len(fresh) < len(enabled):
        raise ReadFailed("read failed: no fresh account is ready and some usage is stale")
    return UNHEALTHY, "no enabled account is ready"


def _login_epoch(text):
    if text is None:
        return None
    iso = str(text)
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        moment = datetime.datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ReadFailed("read failed: loginExpiresAt does not parse") from exc
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def healthy(data, days, now):
    # Every login is parsed before any verdict, so an unreadable login is a read failure in any position.
    # A disabled account is out of rotation: neither its usage status nor its login is judged until it is enabled.
    checked = [(account, _login_epoch(account.get("loginExpiresAt"))) for account in data["accounts"]
               if not _disabled(account)]
    for account, expires in checked:
        number = account.get("number")
        if account.get("usageStatus") != "ok":
            return UNHEALTHY, f"account {number} usage status is not ok"
        if expires is not None and expires < now + days * 86400:
            return UNHEALTHY, f"account {number} login expires within {days:g} days"
    return HEALTHY, "usage ok and logins current on every enabled account"


def will_last(data, max_age, name):
    active = _active(data)
    if active is None:
        raise ReadFailed("read failed: no active account")
    account = _find(data["accounts"], active)
    if not _fresh(account, max_age):
        raise ReadFailed("read failed: active account usage is not fresh")
    usage = account["usage"]
    if name is None:
        label, row = "weekly window", usage.get("sevenDay")
    else:
        label = name
        row = next((item for item in usage.get("scoped") or []
                    if str(item.get("name")).casefold() == name.casefold()), None)
    if row is None or row.get("willLastToReset") is not False:
        return HEALTHY, f"{label} is not projected to run out"
    return UNHEALTHY, (f"{label} will not last to reset: pct {row['pct']:g}, "
                       f"projected exhaustion {row.get('projectedExhaustionAt')}")


def _execute(args, run, clock):
    opts, words = _split(args)
    if not words or words[0] not in ARG_COUNTS:
        raise UsageError("unknown or missing SUBCOMMAND")
    command, params = words[0], words[1:]
    low, high = ARG_COUNTS[command]
    if not low <= len(params) <= high:
        raise UsageError(f"{command} takes {low} to {high} argument(s)")
    # Every argument is validated before cswap is read, so a usage error never reaches a read.
    max_age = _number(opts.get("max_age", DEFAULT_MAX_AGE), "--max-age", 0)
    given = {}
    if "line" in opts:
        given["line"] = _number(opts["line"], "--line", 1, 100)
    if "weekly_line" in opts:
        given["weekly_line"] = _number(opts["weekly_line"], "--weekly-line", 1, 100)
    if "models" in opts:
        given["models"] = opts["models"]
    number = _count(params[0], "N") if command in ("on-account", "ready", "return-on-time") else None
    minutes = _number(params[1], "MINUTES", 0) if command == "return-on-time" else None
    days = _number(params[0], "DAYS", 0) if command == "healthy" else None
    cswap = opts.get("cswap") or shutil.which("cswap") or os.path.expanduser("~/.local/bin/cswap")
    if command == "on-account":
        return on_account(_list(run, cswap), number)
    if command == "ready":
        return ready(_list(run, cswap), run, cswap, given, max_age, number)
    if command == "return-on-time":
        return return_on_time(_list(run, cswap), run, cswap, given, max_age, number, minutes, params[2], clock)
    if command == "capacity":
        return capacity(_list(run, cswap), run, cswap, given, max_age)
    if command == "healthy":
        return healthy(_list(run, cswap), days, clock())
    return will_last(_list(run, cswap), max_age, params[0] if params else None)


def main(argv=None, run=None, now=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        return HEALTHY
    try:
        code, reason = _execute(args, run or subprocess.run, now or time.time)
    except UsageError as exc:
        print(f"usage: account_probes.py SUBCOMMAND [ARGS] (see --help): {exc}", file=sys.stderr)
        return FAILED
    except ReadFailed as exc:
        print(exc)
        return FAILED
    print(reason)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
