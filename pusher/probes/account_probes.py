#!/usr/bin/env python3
"""Account probes for the pusher's `probe` checks, reading claude-swap (`cswap`). Stdlib only, Python 3.10+.

Usage: python3 pusher/probes/account_probes.py SUBCOMMAND [ARGS] [--cswap PATH] [--line N] [--weekly-line N]
       [--models TEXT] [--max-age SECONDS] [--cache PATH] [--cache-age SECONDS] [--failed-read-ok]

  on-account N                          healthy when account N is the active account
  ready N                               healthy when account N is enabled with fresh usage under every line
                                        that counts
  return-on-time N MINUTES STATE_PATH   healthy unless account N stayed ready and unactivated over MINUTES
  capacity                              healthy when at least one enabled, fresh account is ready
  healthy DAYS                          unhealthy when an enabled account's usage status is not ok or its login
                                        expires within DAYS, or when no account is enabled
  will-last [SCOPED_NAME]               unhealthy when the active account's weekly (or named scoped) window
                                        will not last to its reset

Exit: 0 healthy, 1 unhealthy, 2 usage error or failed read, 3 not judged (only with --failed-read-ok); one
reason line on stdout, accounts named by number.
An account the switcher holds out of rotation (its row says "disabled") is never ready and never counted.
--line defaults to the account's own threshold when its row carries one, else to autoswitch.threshold.
--weekly-line defaults to autoswitch.weeklyThreshold, and to the 5 hour line when that is unset. --models names
the per-model scoped rows that count against the weekly line, comma separated, or "all"; it defaults to the
autoswitch.model setting. --max-age defaults to 1800 seconds.

Every probe on a node shares one reading. The first run makes it, one `cswap list --json` and one
`cswap config list --json`, inside 8 seconds in all, and keeps it without names in a mode 600 file at --cache (default
~/.cache/watchwire-push/accounts.json). Runs in the next --cache-age seconds (default 45) read that file and
start no cswap. A failed reading is kept the same way, so one bad read costs one attempt, not one per probe.
--cache-age 0 reads cswap on every run and writes no file. A reading is kept for the switcher that made it, so
a run that names another --cswap never serves or spoils it.

--failed-read-ok is for a check that should wake only on its own finding. With it, a run that got no reading
from the switcher (cswap did not run, ran out of time, exited nonzero or answered something unreadable) exits 3
with "not judged" on the reason line, and the pusher keeps the check's last verdict. Every other failure still
exits 2: an account that is not listed, stale usage, a stamp or cache that cannot be written.
"""

import datetime
import fcntl
import hashlib
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import time

BUDGET = 8  # seconds for one whole reading, under the pusher's 10 second limit on a probe
DEFAULT_MAX_AGE = 1800
DEFAULT_CACHE_AGE = 45
SETTINGS = {"threshold": "autoswitch.threshold", "weekly": "autoswitch.weeklyThreshold", "model": "autoswitch.model"}
KEPT = ("number", "disabled", "threshold", "usageStatus", "usageAgeSeconds", "usage", "loginExpiresAt")
LOCK_POLL = 0.05  # seconds between tries for the cache lock
HEALTHY, UNHEALTHY, FAILED, NOT_JUDGED = 0, 1, 2, 3
UTC = datetime.timezone.utc
ARG_COUNTS = {"on-account": (1, 1), "ready": (1, 1), "return-on-time": (3, 3), "capacity": (0, 0),
              "healthy": (1, 1), "will-last": (0, 1)}
OPTIONS = {"--cswap": "cswap", "--line": "line", "--weekly-line": "weekly_line", "--models": "models",
           "--max-age": "max_age", "--cache": "cache", "--cache-age": "cache_age"}
FAILED_READ_OK = "--failed-read-ok"


class UsageError(Exception):
    pass


class ReadFailed(Exception):
    """The probe has no verdict: exit 2."""


class NoReading(ReadFailed):
    """The switcher gave no usable reading. This is the one failure --failed-read-ok covers."""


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
        if arg == FAILED_READ_OK:
            continue
        if arg in OPTIONS:
            if not rest:
                raise UsageError(f"{arg} needs a value")
            opts[OPTIONS[arg]] = rest.pop(0)
        elif arg.startswith("--"):
            raise UsageError(f"unknown option {arg}")
        else:
            words.append(arg)
    return opts, words


def _run(run, argv, deadline):
    try:
        proc = run(argv, capture_output=True, text=True, timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as exc:
        raise NoReading("read failed: cswap timed out") from exc
    except OSError as exc:
        raise NoReading("read failed: cswap did not run") from exc
    if proc.returncode != 0:
        raise NoReading(f"read failed: cswap exited {proc.returncode}")
    return proc.stdout


def _list(run, cswap, deadline):
    try:
        data = json.loads(_run(run, [cswap, "list", "--json"], deadline))
    except ValueError as exc:
        raise NoReading("read failed: output is not JSON") from exc
    if not isinstance(data, dict) or not _is_num(data.get("schemaVersion")) or data["schemaVersion"] != 1:
        raise NoReading("read failed: not a schemaVersion 1 answer")
    if not isinstance(data.get("accounts"), list):
        raise NoReading("read failed: accounts is not a list")
    if not data["accounts"]:
        # No verb can judge an empty list, and one that only looks for a fault would call it healthy.
        raise NoReading("read failed: no accounts listed")
    for account in data["accounts"]:
        if not isinstance(account, dict):
            raise NoReading("read failed: an account is not an object")
        if not isinstance(account.get("disabled", False), bool):
            raise NoReading("read failed: disabled is not true or false")
        if "threshold" in account and not _is_num(account["threshold"]):
            raise NoReading("read failed: an account threshold is not a number")
        usage = account.get("usage")
        if isinstance(usage, dict):
            scoped = usage.get("scoped") or []
            if not isinstance(scoped, list):
                raise NoReading("read failed: scoped is not a list")
            rows = [row for row in (usage.get("fiveHour"), usage.get("sevenDay")) if row is not None]
            if any(not isinstance(row, dict) or not _is_num(row.get("pct")) for row in rows + scoped):
                raise NoReading("read failed: a usage row has no numeric pct")
    return data


def _active(data):
    value = data.get("activeAccountNumber")
    if value is None or _is_num(value):
        return value
    raise NoReading("read failed: activeAccountNumber is not a number")


def _settings(run, cswap, deadline):
    """Each setting's text, empty when it is not set, or None for one that could not be read. One call answers
    all three, so a reading costs two starts of cswap."""
    try:
        data = json.loads(_run(run, [cswap, "config", "list", "--json"], deadline))
        values = {row["key"]: row["value"] for row in data["settings"]} if data["schemaVersion"] == 1 else {}
    except (NoReading, ValueError, KeyError, TypeError):
        values = {}
    return {name: None if key not in values else "" if values[key] is None else str(values[key])
            for name, key in SETTINGS.items()}


def _read(run, cswap, deadline):
    """One fresh reading: the active number, each account without its names, and the settings. Both cswap calls
    end by the one deadline."""
    data = _list(run, cswap, deadline)
    return {"active": _active(data), "settings": _settings(run, cswap, deadline),
            "accounts": [{key: account[key] for key in KEPT if key in account} for account in data["accounts"]]}


def _source(cswap):
    """What ties a kept reading to the switcher that made it, with no path or name in the file."""
    return hashlib.sha256(cswap.encode()).hexdigest()[:16]


def _cached(path, source):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not _is_num(data.get("at")) or data.get("source") != source:
        return None
    if isinstance(data.get("failed"), str):
        return data
    accounts, settings = data.get("accounts"), data.get("settings")
    whole = (isinstance(accounts, list) and accounts and all(isinstance(account, dict) for account in accounts)
             and isinstance(settings, dict) and set(settings) == set(SETTINGS) and "active" in data)
    return data if whole else None


def _reading(run, cswap, clock, path, cache_age):
    """The reading every probe judges: a fresh one when cache_age is 0, else the cached one while it is young.
    One lock lets a single run refresh it while the others wait, and a failed reading is cached like a good one.
    The wait for the lock and the reading share one BUDGET, so a run that waited never starts a full reading late."""
    deadline = time.monotonic() + BUDGET
    if not cache_age:
        return _read(run, cswap, deadline)
    source = _source(cswap)
    try:
        _private_folder(path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        lock = os.open(f"{path}.lock", flags, 0o600)
    except OSError as exc:
        raise ReadFailed("read failed: cannot open the cache lock") from exc
    try:
        _take(lock, deadline)
        now = clock()
        reading = _cached(path, source)
        if reading is None or not 0 <= now - reading["at"] <= cache_age:
            try:
                reading = dict(_read(run, cswap, deadline), at=now, source=source)
            except NoReading as exc:
                reading = {"at": now, "source": source, "failed": str(exc)}
            _write_json(path, reading, "cache")
    finally:
        os.close(lock)
    if "failed" in reading:
        raise NoReading(reading["failed"])
    for account in reading["accounts"]:
        if _is_num(account.get("usageAgeSeconds")):
            account["usageAgeSeconds"] += now - reading["at"]
    return reading


def _take(lock, deadline):
    """Hold the cache lock, or fail by the deadline. The lock is asked for without blocking, so the wait is
    counted against the reading's budget and a refusal from the operating system is a failed read, not a crash."""
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise NoReading("read failed: the shared reading was not ready in time") from None
            time.sleep(LOCK_POLL)
        except OSError as exc:
            raise ReadFailed("read failed: cannot take the cache lock") from exc


def _private_folder(path):
    """Make the folder of path, for this user alone. A folder that is already there is closed to others
    too, unless it is the home folder or another user's: those are not the probe's to change. Its special
    bits are kept. A path with no folder part names the current folder, which is left as it is."""
    if os.path.dirname(path) in ("", "."):
        return
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, mode=0o700, exist_ok=True)
    home = os.path.expanduser("~")
    st = os.stat(folder)
    if st.st_uid == os.getuid() and not (os.path.exists(home) and os.path.samefile(folder, home)):
        os.chmod(folder, stat.S_IMODE(st.st_mode) & ~0o077)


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
        raise NoReading("read failed: a threshold setting is not a number") from exc
    if not math.isfinite(value):
        raise NoReading("read failed: a threshold setting is not a number")
    return value


def _model_set(text):
    return frozenset(item.strip().casefold() for item in text.split(",") if item.strip())


def _setting(settings, name):
    if settings[name] is None:
        raise NoReading(f"read failed: the {SETTINGS[name]} setting could not be read")
    return settings[name].strip()


def _lines(settings, given):
    """(line, default, weekly, models): line is the --line value or None, default is autoswitch.threshold for an
    account with no threshold of its own, and weekly is None when no weekly line is set. A setting an option
    replaces is never needed, so its failed read fails nothing."""
    default = None if "line" in given else _config_number(_setting(settings, "threshold"))
    if "weekly_line" in given:
        weekly = given["weekly_line"]
    else:
        text = _setting(settings, "weekly")
        weekly = _config_number(text) if text else None
    models = _model_set(given["models"] if "models" in given else _setting(settings, "model"))
    return given.get("line"), default, weekly, models


def _read_stamp(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data["since"] if isinstance(data, dict) and _is_num(data.get("since")) else None


def _write_json(path, value, what):
    """Write through a new mode 600 file and a rename. Whatever sits at the temporary name is removed first and
    never opened, so a link planted there is neither followed nor given the value, and no old mode is kept."""
    tmp = f"{path}.tmp"
    try:
        _private_folder(path)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
            json.dump(value, handle)
        os.replace(tmp, path)
    except OSError as exc:
        raise ReadFailed(f"read failed: cannot write the {what}") from exc


def _clear_stamp(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ReadFailed("read failed: cannot remove the stamp") from exc


def on_account(data, number):
    _find(data["accounts"], number)
    if data["active"] == number:
        return HEALTHY, f"account {number} is active"
    return UNHEALTHY, f"account {number} is not active"


def ready(data, given, max_age, number):
    account = _find(data["accounts"], number)
    if _disabled(account):
        return UNHEALTHY, f"account {number} is disabled"
    if not _fresh(account, max_age):
        raise ReadFailed(f"read failed: account {number} usage is not fresh")
    if _ready(account, _lines(data["settings"], given)):
        return HEALTHY, f"account {number} is ready"
    return UNHEALTHY, f"account {number} is not ready"


def return_on_time(data, given, max_age, number, minutes, path, clock):
    account = _find(data["accounts"], number)
    if _disabled(account):
        # The engine never returns to a slot held out of rotation, so there is no return to time.
        _clear_stamp(path)
        return HEALTHY, f"account {number} is disabled"
    if data["active"] == number:
        # Active is read from the list, not from usage, so stale usage never keeps an old stamp alive.
        _clear_stamp(path)
        return HEALTHY, f"account {number} is active"
    if not _fresh(account, max_age):
        raise ReadFailed(f"read failed: account {number} usage is not fresh")
    if not _ready(account, _lines(data["settings"], given)):
        _clear_stamp(path)
        return HEALTHY, f"account {number} is not ready"
    now = clock()
    since = _read_stamp(path)
    if since is None:
        _write_json(path, {"since": now}, "stamp")
        return HEALTHY, f"account {number} is ready and waiting to be made active"
    if now - since <= minutes * 60:
        return HEALTHY, f"account {number} has been ready for {minutes:g} minutes or less"
    return UNHEALTHY, f"account {number} has been ready for over {minutes:g} minutes and is not active"


def capacity(data, given, max_age):
    lines = _lines(data["settings"], given)
    enabled = [account for account in data["accounts"] if not _disabled(account)]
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
        raise NoReading("read failed: loginExpiresAt does not parse") from exc
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def healthy(data, days, now):
    # Every login is parsed before any verdict, so an unreadable login is a read failure in any position.
    # A disabled account is out of rotation: neither its usage status nor its login is judged until it is enabled.
    checked = [(account, _login_epoch(account.get("loginExpiresAt"))) for account in data["accounts"]
               if not _disabled(account)]
    if not checked:
        # Nothing was judged, so "all fine" would be a verdict about no account at all.
        return UNHEALTHY, "no account is enabled"
    for account, expires in checked:
        number = account.get("number")
        if account.get("usageStatus") != "ok":
            return UNHEALTHY, f"account {number} usage status is not ok"
        if expires is not None and expires < now + days * 86400:
            return UNHEALTHY, f"account {number} login expires within {days:g} days"
    return HEALTHY, "usage ok and logins current on every enabled account"


def will_last(data, max_age, name):
    active = data["active"]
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
    cache_age = _number(opts.get("cache_age", DEFAULT_CACHE_AGE), "--cache-age", 0)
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
    cache = opts.get("cache") or os.path.expanduser("~/.cache/watchwire-push/accounts.json")
    data = _reading(run, cswap, clock, cache, cache_age)
    if command == "on-account":
        return on_account(data, number)
    if command == "ready":
        return ready(data, given, max_age, number)
    if command == "return-on-time":
        return return_on_time(data, given, max_age, number, minutes, params[2], clock)
    if command == "capacity":
        return capacity(data, given, max_age)
    if command == "healthy":
        return healthy(data, days, clock())
    return will_last(data, max_age, params[0] if params else None)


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
    except NoReading as exc:
        if FAILED_READ_OK in args:
            print(f"{exc}; not judged")
            return NOT_JUDGED
        print(exc)
        return FAILED
    except ReadFailed as exc:
        print(exc)
        return FAILED
    print(reason)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
