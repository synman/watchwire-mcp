import datetime
import errno
import fcntl
import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "pusher" / "probes" / "account_probes.py"
spec = importlib.util.spec_from_file_location("account_probes", SCRIPT)
ap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ap)

CSWAP = "/fake/bin/cswap"
NOW = 1000.0
NOW_DATE = datetime.datetime(2026, 12, 24, tzinfo=datetime.timezone.utc).timestamp()
LIST = ("list", "--json")
CONFIG = ("config", "list", "--json")
THRESHOLD, WEEKLY, MODEL = "autoswitch.threshold", "autoswitch.weeklyThreshold", "autoswitch.model"
SPENT = {"fiveHour": {"pct": 99.0}}
SEVEN_FALSE = {"fiveHour": {"pct": 10.0},
               "sevenDay": {"pct": 59.0, "willLastToReset": False, "projectedExhaustionAt": "2026-12-26T11:25:36Z"}}
SCOPED_FALSE = {"sevenDay": {"pct": 20.0, "willLastToReset": True},
                "scoped": [{"name": "Fable", "pct": 80.0, "willLastToReset": False,
                            "projectedExhaustionAt": "2026-12-25T08:48:08Z"}]}


def seven(pct):
    return {"fiveHour": {"pct": 10.0}, "sevenDay": {"pct": pct}}


def scoped_usage(pct, name="Fable"):
    return {"fiveHour": {"pct": 10.0}, "sevenDay": {"pct": 20.0}, "scoped": [{"name": name, "pct": pct}]}


class FakeCswap:
    """Answers cswap argv by the arguments after the program; a reply is (returncode, stdout) or an exception."""

    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        reply = self.replies[tuple(argv[1:])]
        if isinstance(reply, BaseException):
            raise reply
        code, out, *err = reply
        return subprocess.CompletedProcess(argv, code, out, "".join(err))


def listing(*accounts, active=1, schema=1):
    return json.dumps({"schemaVersion": schema, "activeAccountNumber": active, "accounts": list(accounts)})


def acct(number, *, usage=None, age=24.4, status="ok", login=None, disabled=None, threshold=None):
    if usage is None:
        usage = {"fiveHour": {"pct": 10.0}, "sevenDay": {"pct": 20.0, "willLastToReset": True}}
    row = {"number": number, "usageStatus": status, "usageAgeSeconds": age, "usage": usage,
           "email": "test@example.com", "organization": {"name": "Example Org", "id": "org-0001"}}
    if login:
        row["loginExpiresAt"] = login
    if disabled is not None:
        row["disabled"] = disabled
    if threshold is not None:
        row["threshold"] = threshold
    return row


def config(values, schema=1):
    """`cswap config list --json` for {key: value}, with a setting no probe reads beside them."""
    rows = [{"key": key, "value": value, "isSet": value is not None} for key, value in values.items()]
    return json.dumps({"schemaVersion": schema, "path": "/fake/settings.json",
                       "settings": [{"key": "ui.theme", "value": "auto", "isSet": False}, *rows]})


def cswap(*accounts, active=1, threshold=90.0, weekly=None, model=None, list_reply=None):
    settings = config({THRESHOLD: threshold, WEEKLY: weekly, MODEL: model})
    return FakeCswap({LIST: list_reply or (0, listing(*accounts, active=active)), CONFIG: (0, settings)})


def probe(capsys, fake, *argv, now=NOW):
    code = ap.main(["--cswap", CSWAP, "--cache-age", "0", *argv], run=fake, now=lambda: now)
    return code, capsys.readouterr().out


READY_PAIR = [acct(1), acct(2)]


@pytest.mark.parametrize("accounts,number,before,code,after", [
    pytest.param(READY_PAIR, "1", '{"since": 300}', 0, None, id="active-clears"),
    pytest.param([acct(1), acct(2, usage={"fiveHour": {"pct": 95.0}})], "2", '{"since": 300}', 0, None,
                 id="not-ready-clears"),
    pytest.param(READY_PAIR, "2", None, 0, {"since": NOW}, id="first-ready-writes"),
    pytest.param(READY_PAIR, "2", "garbage", 0, {"since": NOW}, id="unreadable-rewritten"),
    pytest.param(READY_PAIR, "2", '{"since": true}', 0, {"since": NOW}, id="no-number-rewritten"),
    pytest.param(READY_PAIR, "2", '{"since": 400}', 0, {"since": 400}, id="within-window-kept"),
    pytest.param(READY_PAIR, "2", '{"since": 300}', 1, {"since": 300}, id="past-window-kept"),
    pytest.param(READY_PAIR, "9", '{"since": 300}', 2, {"since": 300}, id="missing-untouched"),
    pytest.param([acct(1), acct(2, age=9999)], "2", '{"since": 300}', 2, {"since": 300}, id="stale-untouched"),
    pytest.param([acct(1, age=9999), acct(2)], "1", '{"since": 300}', 0, None, id="active-and-stale-clears"),
    pytest.param([acct(1), acct(2, disabled=True)], "2", '{"since": 300}', 0, None, id="disabled-clears"),
    pytest.param([acct(1), acct(2, disabled=True, age=9999)], "2", '{"since": 300}', 0, None,
                 id="disabled-and-stale-clears"),
    pytest.param([acct(1), acct(2, disabled=False)], "2", '{"since": 300}', 1, {"since": 300},
                 id="disabled-false-still-timed"),
])
def test_return_on_time_state_table(tmp_path, capsys, accounts, number, before, code, after):
    path = tmp_path / "state" / "ready.json"
    if before is not None:
        path.parent.mkdir(parents=True)
        path.write_text(before)
    got, _ = probe(capsys, cswap(*accounts), "return-on-time", number, "10", str(path))
    assert got == code
    if after is None:
        assert not path.exists()
    else:
        assert json.loads(path.read_text()) == after
    if after == {"since": NOW}:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_return_on_time_counted_scoped_row_clears_stamp(tmp_path, capsys):
    path = tmp_path / "state" / "ready.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"since": 300}')
    fake = cswap(acct(1), acct(2, usage=scoped_usage(99.0)), model="fable")
    code, out = probe(capsys, fake, "return-on-time", "2", "10", str(path))
    assert code == 0 and "not ready" in out and not path.exists()


def test_return_on_time_says_a_disabled_account_is_disabled(tmp_path, capsys):
    path = tmp_path / "ready.json"
    path.write_text('{"since": 300}')
    code, out = probe(capsys, cswap(acct(1), acct(2, disabled=True)), "return-on-time", "2", "10", str(path))
    assert (code, out.strip()) == (0, "account 2 is disabled")


def test_on_account_reason_prints_whole_number(capsys):
    _, out = probe(capsys, cswap(acct(1)), "on-account", "1")
    assert out == "account 1 is active\n"


@pytest.mark.parametrize("number,code", [("1", 0), ("2", 1), ("9", 2)])
def test_on_account(capsys, number, code):
    got, _ = probe(capsys, cswap(acct(1), acct(2)), "on-account", number)
    assert got == code


@pytest.mark.parametrize("account,kwargs,code,reason", [
    pytest.param(acct(2), {}, 0, "account 2 is ready", id="idle-and-under-every-line"),
    pytest.param(acct(2, usage={"fiveHour": {"pct": 90.0}}), {}, 1, "account 2 is not ready", id="at-the-line"),
    pytest.param(acct(2, usage={"fiveHour": {"pct": 89.9}}), {}, 0, "account 2 is ready", id="just-under-the-line"),
    pytest.param(acct(2, usage=seven(95.0)), {"weekly": "95"}, 1, "account 2 is not ready", id="weekly-at-its-line"),
    pytest.param(acct(2, usage=scoped_usage(95.0)), {"model": "all"}, 1, "account 2 is not ready",
                 id="counted-model-window-full"),
    pytest.param(acct(2, usage=scoped_usage(95.0)), {}, 0, "account 2 is ready", id="uncounted-model-window-full"),
    pytest.param(acct(2, status="error"), {}, 1, "account 2 is not ready", id="status-not-ok"),
    pytest.param(acct(2, usage={}), {}, 0, "account 2 is ready", id="every-window-reset"),
    pytest.param(acct(2, age=9999), {}, 2, "read failed: account 2 usage is not fresh", id="stale"),
    pytest.param(acct(3), {}, 2, "account 2 is not listed", id="not-listed"),
    pytest.param(acct(2, disabled=True), {}, 1, "account 2 is disabled", id="disabled"),
    pytest.param(acct(2, disabled=True, age=9999), {}, 1, "account 2 is disabled", id="disabled-and-stale"),
    pytest.param(acct(2, disabled=False), {}, 0, "account 2 is ready", id="disabled-false"),
    pytest.param(acct(2, usage={"fiveHour": {"pct": 85.0}}, threshold=80), {}, 1, "account 2 is not ready",
                 id="own-line-below-the-global"),
    pytest.param(acct(2, usage={"fiveHour": {"pct": 95.0}}, threshold=97), {}, 0, "account 2 is ready",
                 id="own-line-above-the-global"),
    pytest.param(acct(2, usage=seven(85.0), threshold=80), {}, 1, "account 2 is not ready",
                 id="own-line-holds-weekly-when-none-set"),
    pytest.param(acct(2, usage=seven(85.0), threshold=80), {"weekly": "95"}, 0, "account 2 is ready",
                 id="set-weekly-line-outranks-own-line"),
])
def test_ready_reads_one_account_whichever_is_active(capsys, account, kwargs, code, reason):
    got, out = probe(capsys, cswap(acct(1), account, active=1, **kwargs), "ready", "2")
    assert (got, out.strip()) == (code, reason)


def test_ready_does_not_ask_which_account_is_active(capsys):
    got, out = probe(capsys, cswap(acct(1, usage=SPENT), acct(2), active=2), "ready", "1")
    assert (got, out.strip()) == (1, "account 1 is not ready")


@pytest.mark.parametrize("accounts,kwargs,code", [
    ((acct(1, usage=SPENT), acct(2)), {}, 0),
    ((acct(1, usage=SPENT), acct(2, usage=SPENT)), {}, 1),
    ((acct(1, usage=SPENT), acct(2, age=9999)), {}, 2),
    ((acct(1, usage=SPENT), acct(2, usage={"sevenDay": {"pct": 20.0}})), {}, 0),
    ((acct(1, usage={"fiveHour": {"pct": 90.0}}),), {}, 1),
    ((acct(1, usage=seven(60.0)),), {"weekly": "50"}, 1),
    ((acct(1, usage=seven(60.0)),), {"weekly": "70"}, 0),
    ((acct(1, usage=seven(60.0)),), {"threshold": "50"}, 1),
    ((acct(1, usage=seven(40.0)),), {"threshold": "50"}, 0),
    ((acct(1, usage=scoped_usage(99.0)),), {"model": None}, 0),
    ((acct(1, usage=scoped_usage(99.0)),), {"model": "all"}, 1),
    ((acct(1, usage=scoped_usage(99.0)),), {"model": "fable"}, 1),
    ((acct(1, usage=scoped_usage(99.0, "Fable")),), {"model": "other"}, 0),
    ((acct(1, usage=scoped_usage(90.0)),), {"model": "fable"}, 1),
    ((acct(1, status="stale"),), {}, 1),
    ((acct(1, usage=SPENT), acct(2, disabled=True)), {}, 1),
    ((acct(1, usage=SPENT), acct(2, disabled=True, age=9999)), {}, 1),
    ((acct(1, disabled=True), acct(2, disabled=True)), {}, 1),
    ((acct(1, disabled=True), acct(2)), {}, 0),
    ((acct(1, usage=SPENT), acct(2, age=9999), acct(3, disabled=True)), {}, 2),
    ((acct(1, usage={"fiveHour": {"pct": 85.0}}, threshold=80),), {}, 1),
    ((acct(1, usage=scoped_usage(60.0)),), {"model": "fable", "weekly": "50"}, 1),
    ((acct(1, usage=scoped_usage(95.0)),), {"model": "fable", "weekly": "97"}, 0),
    ((acct(1, usage=scoped_usage(99.0)),), {"model": "other,fable"}, 1),
    ((acct(1, usage=scoped_usage(99.0)),), {"model": " other , FABLE "}, 1),
    ((acct(1, age=1800),), {}, 0),
    ((acct(1, age=1801),), {}, 2),
], ids=["one-ready", "all-spent", "stale-none-ready", "no-five-hour-row", "equal-to-line",
        "weekly-line-judges", "weekly-line-clears", "none-weekly-uses-five-hour", "none-weekly-clears",
        "model-none-ignores-scoped", "model-all-counts-scoped", "model-name-counts-scoped",
        "model-other-ignores-scoped", "scoped-equal-to-weekly-not-ready", "status-not-ok-not-ready",
        "only-room-is-disabled", "stale-disabled-is-not-a-failed-read", "every-account-disabled",
        "enabled-one-ready", "stale-enabled-still-a-failed-read", "own-line-judges",
        "scoped-over-the-weekly-line-under-the-5-hour-line", "scoped-under-the-weekly-line-over-the-5-hour-line",
        "models-split-on-commas", "models-trimmed-and-case-folded", "fresh-at-the-default-age",
        "stale-past-the-default-age"])
def test_capacity(capsys, accounts, kwargs, code):
    got, _ = probe(capsys, cswap(*accounts, **kwargs), "capacity")
    assert got == code


def test_capacity_names_the_enabled_account_and_never_a_disabled_one(capsys):
    code, out = probe(capsys, cswap(acct(1, disabled=True), acct(2)), "capacity")
    assert (code, out.strip()) == (0, "account 2 is ready")
    code, out = probe(capsys, cswap(acct(1, usage=SPENT), acct(2, disabled=True)), "capacity")
    assert (code, out.strip()) == (1, "no enabled account is ready")


def test_line_option_outranks_an_account_own_line(capsys):
    fake = cswap(acct(1), acct(2, usage={"fiveHour": {"pct": 85.0}}, threshold=80))
    code, _ = probe(capsys, fake, "ready", "2", "--line", "90")
    assert code == 0


def failing(fake, *settings):
    """The same switcher, whose settings answer leaves these out."""
    code, out = fake.replies[CONFIG]
    answer = json.loads(out)
    answer["settings"] = [row for row in answer["settings"] if row["key"] not in settings]
    fake.replies[CONFIG] = (code, json.dumps(answer))
    return fake


@pytest.mark.parametrize("setting,options,code", [
    (THRESHOLD, [], 2), (THRESHOLD, ["--line", "90"], 0),
    (WEEKLY, [], 2), (WEEKLY, ["--weekly-line", "90"], 0),
    (MODEL, [], 2), (MODEL, ["--models", "all"], 0),
], ids=["line-needed", "line-replaced", "weekly-needed", "weekly-replaced", "models-needed", "models-replaced"])
def test_a_setting_that_cannot_be_read_fails_only_a_run_that_needs_it(capsys, setting, options, code):
    got, out = probe(capsys, failing(cswap(acct(1)), setting), "capacity", *options)
    assert got == code
    assert code == 0 or out.startswith(f"read failed: the {setting} setting could not be read")


@pytest.mark.parametrize("reply", [
    (1, ""), subprocess.TimeoutExpired("cswap", 1), OSError("gone"), (0, "garbage"), (0, "[]"), (0, "{}"),
    (0, config({THRESHOLD: 90.0, WEEKLY: None, MODEL: None}, schema=2)),
    (0, json.dumps({"schemaVersion": 1, "settings": 5})), (0, json.dumps({"schemaVersion": 1, "settings": [5]})),
    (0, json.dumps({"schemaVersion": 1, "settings": [{"key": THRESHOLD}]})),
    (0, json.dumps({"schemaVersion": 1, "settings": [{"key": [], "value": 1}]})),
], ids=["exit-1", "timed-out", "did-not-run", "not-json", "a-list", "empty", "another-schema", "rows-not-a-list",
        "row-not-an-object", "row-with-no-value", "key-not-text"])
def test_settings_that_cannot_be_read_fail_only_the_runs_that_need_one(capsys, reply):
    fake = cswap(acct(1))
    fake.replies[CONFIG] = reply
    assert probe(capsys, fake, "capacity") == (2, "read failed: the autoswitch.threshold setting could not be read\n")
    code, out = probe(capsys, fake, "capacity", "--failed-read-ok")
    assert code == 3 and out.endswith("; not judged\n")
    assert probe(capsys, fake, "capacity", "--line", "90", "--weekly-line", "90", "--models", "all")[0] == 0
    assert probe(capsys, fake, "healthy", "7", now=NOW_DATE)[0] == 0


def test_each_setting_reaches_the_rule_it_names(capsys):
    assert probe(capsys, cswap(acct(1, usage=seven(60.0)), threshold=50.0), "capacity")[0] == 1
    assert probe(capsys, cswap(acct(1, usage=seven(60.0)), weekly=50.0), "capacity")[0] == 1
    assert probe(capsys, cswap(acct(1, usage={"fiveHour": {"pct": 60.0}}), weekly=50.0), "capacity")[0] == 0
    assert probe(capsys, cswap(acct(1, usage=scoped_usage(95.0)), model="Opus,Fable"), "capacity")[0] == 1
    assert probe(capsys, cswap(acct(1, usage=scoped_usage(95.0))), "capacity")[0] == 0
    assert probe(capsys, cswap(acct(1, usage=scoped_usage(95.0, name=""))), "capacity")[0] == 0


@pytest.mark.parametrize("argv", [["on-account", "1"], ["healthy", "7"], ["will-last"]])
def test_a_verb_that_reads_no_line_never_needs_a_setting(capsys, argv):
    got, _ = probe(capsys, failing(cswap(acct(1)), THRESHOLD, WEEKLY, MODEL), *argv, now=NOW_DATE)
    assert got == 0


CYCLE = [["on-account", "1"], ["on-account", "2"], ["on-account", "3"], ["ready", "1"], ["ready", "2"],
         ["ready", "3"], ["capacity"], ["healthy", "7"], ["will-last"], ["will-last", "Fable"],
         ["return-on-time", "2", "5", "STAMP"]]


def cycle(capsys, fake, tmp_path, now=NOW_DATE, age="45"):
    """Every probe of one pusher cycle against one cache file; the exit code of each."""
    cache = tmp_path / "cache" / "accounts.json"
    codes = []
    for argv in CYCLE:
        args = [str(tmp_path / "stamp.json") if arg == "STAMP" else arg for arg in argv]
        codes.append(ap.main(["--cswap", CSWAP, "--cache", str(cache), "--cache-age", age, *args],
                             run=fake, now=lambda: now))
    capsys.readouterr()
    return cache, codes


def three(**kwargs):
    return cswap(acct(1), acct(2, usage=SPENT), acct(3), **kwargs)


def test_a_whole_cycle_of_probes_starts_cswap_twice(capsys, tmp_path):
    fake = three()
    _, codes = cycle(capsys, fake, tmp_path)
    assert [tuple(argv[1:]) for argv, _ in fake.calls] == [LIST, CONFIG]
    assert codes == [0, 1, 1, 0, 1, 0, 0, 0, 0, 0, 0]


def test_the_next_cycle_reads_cswap_again_once_the_reading_is_old(capsys, tmp_path):
    fake = three()
    cycle(capsys, fake, tmp_path, now=NOW_DATE)
    cycle(capsys, fake, tmp_path, now=NOW_DATE + 45)
    assert len(fake.calls) == 2
    cycle(capsys, fake, tmp_path, now=NOW_DATE + 46)
    assert len(fake.calls) == 4
    cycle(capsys, fake, tmp_path, now=NOW_DATE + 40)
    assert len(fake.calls) == 6, "a reading stamped in the future is not trusted"


def test_a_failed_reading_costs_one_start_and_fails_every_probe_of_the_cycle(capsys, tmp_path):
    fake = cswap(list_reply=(1, ""))
    _, codes = cycle(capsys, fake, tmp_path)
    assert [tuple(argv[1:]) for argv, _ in fake.calls] == [LIST]
    assert codes == [2] * len(CYCLE)
    fake.replies[LIST] = (0, listing(acct(1), acct(2), acct(3)))
    _, codes = cycle(capsys, fake, tmp_path, now=NOW_DATE + 46)
    assert len(fake.calls) == 3 and 2 not in codes


def test_cache_age_zero_reads_cswap_on_every_run_and_writes_no_file(capsys, tmp_path):
    fake = three()
    cache, _ = cycle(capsys, fake, tmp_path, age="0")
    assert len(fake.calls) == 2 * len(CYCLE)
    assert not cache.parent.exists()


def test_the_cache_file_is_private_and_holds_no_name(capsys, tmp_path):
    cache, _ = cycle(capsys, three(), tmp_path)
    text = cache.read_text()
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert stat.S_IMODE((cache.parent / "accounts.json.lock").stat().st_mode) == 0o600
    assert stat.S_IMODE(cache.parent.stat().st_mode) == 0o700
    assert sorted(path.name for path in cache.parent.iterdir()) == ["accounts.json", "accounts.json.lock"]
    for banned in ("@", "Example Org", "org-0001", "email", "organization"):
        assert banned not in text
    assert json.loads(text)["at"] == NOW_DATE


WHOLE = {"at": NOW_DATE, "source": ap._source(CSWAP), "active": 1, "accounts": [acct(1)],
         "settings": {"threshold": "90.0", "weekly": "", "model": ""}}
BROKEN = {"not-json": "garbage", "a-list": [], "at-not-a-number": dict(WHOLE, at=True),
          "failed-not-text": {"at": NOW_DATE, "source": ap._source(CSWAP), "failed": 7},
          "account-not-an-object": dict(WHOLE, accounts=[1]),
          "made-by-another-switcher": dict(WHOLE, source=ap._source("/other/bin/cswap")),
          "a-failure-of-another-switcher": {"at": NOW_DATE, "source": ap._source("/other/bin/cswap"),
                                            "failed": "read failed: cswap did not run"},
          "no-source": {key: value for key, value in WHOLE.items() if key != "source"},
          "accounts-not-a-list": dict(WHOLE, accounts={}), "a-setting-missing": dict(WHOLE, settings={"model": "all"}),
          "settings-not-an-object": dict(WHOLE, settings=[]), "settings-a-number": dict(WHOLE, settings=5),
          "at-text": dict(WHOLE, at="soon"),
          "no-accounts": dict(WHOLE, accounts=[]),
          "no-active": {key: value for key, value in WHOLE.items() if key != "active"}}


def test_a_whole_cached_reading_is_served_without_cswap(capsys, tmp_path):
    cache = tmp_path / "cache" / "accounts.json"
    cache.parent.mkdir()
    cache.write_text(json.dumps(WHOLE))
    fake = three()
    cycle(capsys, fake, tmp_path)
    assert fake.calls == []


@pytest.mark.parametrize("value", list(BROKEN.values()), ids=list(BROKEN))
def test_a_cache_file_that_is_not_a_whole_reading_is_read_again(capsys, tmp_path, value):
    cache = tmp_path / "cache" / "accounts.json"
    cache.parent.mkdir()
    cache.write_text(value if isinstance(value, str) else json.dumps(value))
    fake = three()
    cycle(capsys, fake, tmp_path)
    assert len(fake.calls) == 2


def test_a_cached_reading_ages_while_it_waits(capsys, tmp_path):
    fake = cswap(acct(1, age=1790))
    cache = str(tmp_path / "accounts.json")
    run = lambda now: ap.main(["--cswap", CSWAP, "--cache", cache, "ready", "1"], run=fake, now=lambda: now)
    assert run(NOW) == 0
    assert run(NOW + 10) == 0
    assert run(NOW + 11) == 2
    assert "usage is not fresh" in capsys.readouterr().out
    assert len(fake.calls) == 2


def test_a_cache_that_cannot_be_written_is_a_failed_read(capsys, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    code = ap.main(["--cswap", CSWAP, "--cache", str(blocker / "accounts.json"), "capacity"], run=three(),
                   now=lambda: NOW)
    assert code == 2 and capsys.readouterr().out.startswith("read failed: cannot open the cache lock")


def test_every_cswap_call_of_one_reading_shares_the_budget(capsys, monkeypatch):
    ticks = iter([100.0, 103.0, 120.0])
    monkeypatch.setattr(ap.time, "monotonic", lambda: next(ticks))
    fake = three()
    probe(capsys, fake, "capacity")
    assert [kwargs["timeout"] for _, kwargs in fake.calls] == [5.0, 0.1]
    assert ap.BUDGET == 8


@pytest.mark.parametrize("argv,code,reason", [
    (["capacity"], 3, "read failed: cswap exited 1; not judged"),
    (["return-on-time", "2", "5", "STAMP"], 3, "read failed: cswap exited 1; not judged"),
    (["bogus"], 2, ""),
])
def test_failed_read_ok_answers_not_judged_and_never_healthy_when_the_switcher_gave_no_reading(
        capsys, tmp_path, argv, code, reason):
    args = [str(tmp_path / "stamp.json") if arg == "STAMP" else arg for arg in argv]
    got, out = probe(capsys, cswap(list_reply=(1, "")), *args, "--failed-read-ok")
    assert (got, out.strip()) == (code, reason)


def test_failed_read_ok_leaves_an_unhealthy_finding_unhealthy(capsys):
    got, out = probe(capsys, cswap(acct(1, usage=SPENT)), "--failed-read-ok", "capacity")
    assert (got, out.strip()) == (1, "no enabled account is ready")


FAKE_CSWAP = """#!/bin/sh
echo "$*" >> "{log}"
case "$1" in
  list) sleep 0.4; cat "{answer}" ;;
  *) cat "{settings}" ;;
esac
"""


def test_probes_running_at_once_share_one_reading(tmp_path):
    """Six real probe processes at once, as a pusher runs them: one takes the lock and reads, the rest wait.

    The test holds the lock itself while the six start, so all of them are waiting for it when it is let go:
    the overlap does not rest on how fast six interpreters start."""
    log, answer, fake = tmp_path / "starts.log", tmp_path / "answer.json", tmp_path / "cswap"
    settings = tmp_path / "settings.json"
    settings.write_text(config({THRESHOLD: 90.0, WEEKLY: None, MODEL: None}))
    answer.write_text(listing(acct(1), acct(2, usage=SPENT), acct(3)))
    fake.write_text(FAKE_CSWAP.format(log=log, answer=answer, settings=settings))
    fake.chmod(0o700)
    cache = tmp_path / "c" / "accounts.json"
    cache.parent.mkdir(mode=0o700)
    argv = [sys.executable, str(SCRIPT), "--cswap", str(fake), "--cache", str(cache), "--line", "90"]
    verbs = [["ready", "1"], ["ready", "2"], ["ready", "3"], ["capacity"], ["on-account", "1"], ["will-last"]]
    held = os.open(f"{cache}.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    procs = []
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        for verb in verbs:
            procs.append(subprocess.Popen(argv + verb, stdout=subprocess.PIPE, text=True))
        time.sleep(1.5)
        assert not log.exists(), "a probe read the switcher without the lock"
        fcntl.flock(held, fcntl.LOCK_UN)
        codes = [proc.wait(timeout=30) for proc in procs]
    finally:
        os.close(held)
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
    assert codes == [0, 1, 0, 0, 0, 0]
    assert sorted(log.read_text().splitlines()) == ["config list --json", "list --json"]


def test_a_usage_error_makes_no_cache_folder(capsys, tmp_path):
    cache = tmp_path / "cache" / "accounts.json"
    assert ap.main(["--cswap", CSWAP, "--cache", str(cache), "ready", "x"], run=FakeCswap({})) == 2
    assert ap.main(["--cswap", CSWAP, "--cache", str(cache), "--cache-age", "-1", "capacity"], run=FakeCswap({})) == 2
    assert not cache.parent.exists()


def test_models_option_outranks_the_model_setting(capsys):
    assert probe(capsys, cswap(acct(1, usage=scoped_usage(99.0))), "capacity", "--models", "all")[0] == 1
    assert probe(capsys, cswap(acct(1, usage=scoped_usage(99.0)), model="all"), "capacity", "--models", "x")[0] == 0


def test_line_options_override_config(capsys):
    assert probe(capsys, cswap(acct(1, usage={"fiveHour": {"pct": 60.0}})), "capacity", "--line", "50")[0] == 1
    assert probe(capsys, cswap(acct(1, usage=seven(60.0))), "capacity", "--weekly-line", "50")[0] == 1


@pytest.mark.parametrize("max_age,code", [("50", 2), ("200", 0)])
def test_max_age_decides_freshness(capsys, max_age, code):
    got, _ = probe(capsys, cswap(acct(1, age=100)), "capacity", "--max-age", max_age)
    assert got == code


@pytest.mark.parametrize("accounts,code", [
    ([acct(1, login="2027-01-10T02:17:52Z"), acct(2)], 0),
    ([acct(1), acct(2, status="stale")], 1),
    ([acct(1, login="2026-12-28T00:00:00Z")], 1),
    ([acct(1, login="next tuesday")], 2),
    ([acct(1)], 0),
    ([acct(1), acct(2, status="stale", disabled=True)], 0),
    ([acct(1), acct(2, login="2026-12-28T00:00:00Z", disabled=True)], 0),
    ([acct(1), acct(2, login="next tuesday", disabled=True)], 0),
    ([acct(1), acct(2, status="stale", disabled=False)], 1),
    ([acct(1, status="stale"), acct(2, login="next tuesday")], 2),
    ([acct(1, login="2026-12-28T00:00:00Z"), acct(2, login="next tuesday")], 2),
    ([acct(1, disabled=True)], 1),
    ([acct(1, disabled=True), acct(2, disabled=True, login="next tuesday")], 1),
], ids=["all-fine", "status-not-ok", "login-inside-window", "login-unparseable", "no-login-passes",
        "disabled-status-not-judged", "disabled-login-not-judged", "disabled-login-not-parsed",
        "disabled-false-is-judged", "unreadable-login-after-a-bad-status",
        "unreadable-login-after-a-near-login", "the-only-account-disabled", "every-account-disabled"])
def test_healthy(capsys, accounts, code):
    got, _ = probe(capsys, cswap(*accounts), "healthy", "7", now=NOW_DATE)
    assert got == code


@pytest.mark.parametrize("accounts,args,code", [
    ([acct(1, usage=SEVEN_FALSE)], [], 1),
    ([acct(1)], [], 0),
    ([acct(1, usage={"fiveHour": {"pct": 10.0}})], [], 0),
    ([acct(1, usage=SCOPED_FALSE)], ["fable"], 1),
    ([acct(1, usage=SCOPED_FALSE)], ["Other"], 0),
    ([acct(1, usage=SEVEN_FALSE)], ["Fable"], 0),
    ([acct(1, age=9999)], [], 2),
    ([acct(1, usage={"sevenDay": {"pct": 0.0}})], [], 0),
], ids=["weekly-false", "weekly-true", "weekly-absent", "named-row-ignores-case", "named-row-absent",
        "named-ignores-weekly", "stale-active", "weekly-with-no-projection"])
def test_will_last(capsys, accounts, args, code):
    got, _ = probe(capsys, cswap(*accounts), "will-last", *args)
    assert got == code


BOOL_PCT = listing(acct(1, usage={"fiveHour": {"pct": True}}))
READ_FAILURES = [
    pytest.param((1, ""), id="nonzero-exit"),
    pytest.param(subprocess.TimeoutExpired(cmd="cswap", timeout=20), id="timeout"),
    pytest.param(OSError("no cswap"), id="oserror"),
    pytest.param((0, "not json"), id="not-json"),
    pytest.param((0, listing(acct(1), schema=2)), id="schema-2"),
    pytest.param((0, json.dumps({"schemaVersion": 1, "activeAccountNumber": 1, "accounts": {}})),
                 id="accounts-not-list"),
    pytest.param((0, BOOL_PCT), id="bool-pct"),
    pytest.param((0, listing(acct(1, disabled="yes"))), id="disabled-not-a-bool"),
    pytest.param((0, listing(acct(1, threshold="80"))), id="own-line-not-a-number"),
    pytest.param((0, listing(acct(1, usage={"fiveHour": {"pct": 10.0}, "scoped": [{"name": "Fable", "pct": "high"}]}))),
                 id="scoped-pct-not-a-number"),
    pytest.param((0, listing(acct(1, usage={"fiveHour": {"pct": 10.0}, "scoped": [{"name": "Fable"}]}))),
                 id="scoped-row-without-pct"),
    pytest.param((0, listing(acct(1, usage={"fiveHour": {"pct": 10.0}, "scoped": ["Fable"]}))),
                 id="scoped-row-not-an-object"),
    pytest.param((0, listing()), id="no-accounts"),
    pytest.param((0, listing(acct(1), active="one")), id="active-not-a-number"),
    pytest.param((0, json.dumps({"schemaVersion": 1, "activeAccountNumber": 1, "accounts": [1]})),
                 id="account-not-an-object"),
    pytest.param((0, listing(acct(1, usage={"fiveHour": {"pct": 10.0}, "scoped": "Fable"}))), id="scoped-not-a-list"),
]


@pytest.mark.parametrize("reply", READ_FAILURES)
def test_read_failures_exit_two(capsys, reply):
    code, out = probe(capsys, cswap(list_reply=reply), "capacity")
    assert code == 2 and out.startswith("read failed")


@pytest.mark.parametrize("argv", [["capacity"], ["healthy", "7"], ["on-account", "1"], ["ready", "1"], ["will-last"],
                                  ["return-on-time", "1", "5", "PATH"]])
def test_an_empty_account_list_is_a_failed_read_for_every_verb(capsys, tmp_path, argv):
    args = [str(tmp_path / "stamp.json") if arg == "PATH" else arg for arg in argv]
    code, out = probe(capsys, cswap(), *args, now=NOW_DATE)
    assert (code, out) == (2, "read failed: no accounts listed\n")


def test_a_failed_cswap_call_says_its_exit_code_and_nothing_cswap_printed(capsys):
    reply = (3, "out: test@example.com", "error: Example Org token for test@example.com")
    code, out = probe(capsys, cswap(list_reply=reply), "capacity")
    assert (code, out) == (2, "read failed: cswap exited 3\n")


@pytest.mark.parametrize("argv", [
    ["on-account", "1"],
    ["ready", "2"],
    ["return-on-time", "2", "10", "PATH"],
    ["capacity"],
    ["healthy", "7"],
    ["will-last"],
])
def test_reason_is_one_line_without_email_or_organisation(argv, tmp_path, capsys):
    fake = cswap(acct(1, login="2027-01-10T02:17:52Z"), acct(2, usage=SPENT, login="2027-01-10T02:17:52Z"))
    args = [str(tmp_path / "ready.json") if arg == "PATH" else arg for arg in argv]
    _, out = probe(capsys, fake, *args, now=NOW_DATE)
    assert len(out.splitlines()) == 1
    for banned in ("@", "Example Org", "org-0001"):
        assert banned not in out


@pytest.mark.parametrize("argv", [
    [], ["bogus"], ["on-account"], ["on-account", "x"], ["on-account", "2.5"], ["on-account", "0"],
    ["return-on-time", "1", "x", "p"], ["return-on-time", "0", "10", "p"], ["return-on-time", "1", "10"],
    ["ready"], ["ready", "0"], ["ready", "x"], ["ready", "1", "2"],
    ["healthy", "-1"], ["capacity", "--line", "0"], ["capacity", "--line", "abc"], ["capacity", "--line"],
    ["capacity", "--max-age", "-1"], ["capacity", "--models"], ["will-last", "a", "b"], ["capacity", "--nope"],
])
def test_usage_errors_exit_two_without_reading(argv, capsys):
    fake = FakeCswap({})
    assert ap.main(["--cswap", CSWAP, *argv], run=fake, now=lambda: NOW) == 2
    assert fake.calls == []
    assert "usage" in capsys.readouterr().err


# What --failed-read-ok covers, and what it never hides.

def test_healthy_says_no_account_is_enabled_and_never_all_fine(capsys):
    code, out = probe(capsys, cswap(acct(1, disabled=True), acct(2, disabled=True)), "healthy", "7", now=NOW_DATE)
    assert (code, out) == (1, "no account is enabled\n")


@pytest.mark.parametrize("reply", READ_FAILURES)
def test_failed_read_ok_covers_every_way_the_switcher_gives_no_reading(capsys, reply):
    code, out = probe(capsys, cswap(list_reply=reply), "capacity", "--failed-read-ok")
    assert code == 3 and out.startswith("read failed") and out.endswith("; not judged\n")


@pytest.mark.parametrize("fake,argv", [
    (failing(cswap(acct(1)), THRESHOLD), ["capacity"]),
    (cswap(acct(1), threshold="high"), ["capacity"]),
    (cswap(acct(1, login="next tuesday")), ["healthy", "7"]),
], ids=["a-setting-not-read", "a-setting-not-a-number", "a-login-that-does-not-parse"])
def test_failed_read_ok_covers_a_setting_or_a_login_the_switcher_answered_unreadably(capsys, fake, argv):
    assert probe(capsys, fake, *argv)[0] == 2
    code, out = probe(capsys, fake, *argv, "--failed-read-ok")
    assert code == 3 and out.endswith("; not judged\n")


def unwritable(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    return str(blocker / "ready.json")


def unremovable(tmp_path):
    stamp = tmp_path / "stamp"
    (stamp / "inside").mkdir(parents=True)
    return str(stamp)


NOT_COVERED = [
    pytest.param(lambda tmp: (cswap(acct(1), acct(2)), ["return-on-time", "9", "5", str(tmp / "s.json")]),
                 "account 9 is not listed", id="an-account-that-is-not-listed"),
    pytest.param(lambda tmp: (cswap(acct(1), acct(2)), ["ready", "9"]),
                 "account 9 is not listed", id="ready-for-an-account-that-is-not-listed"),
    pytest.param(lambda tmp: (cswap(acct(1), acct(2)), ["return-on-time", "2", "5", unwritable(tmp)]),
                 "read failed: cannot write the stamp", id="a-stamp-that-cannot-be-written"),
    pytest.param(lambda tmp: (cswap(acct(1), acct(2)), ["return-on-time", "1", "5", unremovable(tmp)]),
                 "read failed: cannot remove the stamp", id="a-stamp-that-cannot-be-removed"),
    pytest.param(lambda tmp: (cswap(acct(1), acct(2, age=9999)), ["return-on-time", "2", "5", str(tmp / "s.json")]),
                 "read failed: account 2 usage is not fresh", id="stale-usage-on-return-on-time"),
    pytest.param(lambda tmp: (cswap(acct(1), acct(2, age=9999)), ["ready", "2"]),
                 "read failed: account 2 usage is not fresh", id="stale-usage-on-ready"),
    pytest.param(lambda tmp: (cswap(acct(1, usage=SPENT), acct(2, age=9999)), ["capacity"]),
                 "read failed: no fresh account is ready and some usage is stale", id="stale-usage-on-capacity"),
    pytest.param(lambda tmp: (cswap(acct(1, age=9999)), ["will-last"]),
                 "read failed: active account usage is not fresh", id="stale-usage-on-will-last"),
    pytest.param(lambda tmp: (cswap(acct(1), active=None), ["will-last"]),
                 "read failed: no active account", id="no-active-account"),
]


@pytest.mark.parametrize("build,reason", NOT_COVERED)
def test_failed_read_ok_hides_no_failure_but_a_missing_reading(capsys, tmp_path, build, reason):
    fake, argv = build(tmp_path)
    assert probe(capsys, fake, *argv) == (2, reason + "\n")
    assert probe(capsys, fake, *argv, "--failed-read-ok") == (2, reason + "\n")


def test_an_overdue_return_never_reads_up_for_one_failed_read(capsys, tmp_path):
    stamp = tmp_path / "stamp.json"
    stamp.write_text('{"since": 300}')
    argv = ["return-on-time", "2", "5", str(stamp), "--failed-read-ok"]
    good, bad = cswap(acct(1), acct(2)), cswap(list_reply=(1, ""))
    codes = [probe(capsys, fake, *argv)[0] for fake in (good, bad, good)]
    assert codes == [1, 3, 1]
    assert ap.NOT_JUDGED == 3 and ap.HEALTHY == 0


# The cache: its lock, its budget, its switcher, its writer.

def cached(capsys, fake, cache, *argv, now=NOW, program=CSWAP):
    code = ap.main(["--cswap", program, "--cache", str(cache), *argv], run=fake, now=lambda: now)
    return code, capsys.readouterr().out


def test_the_default_cache_age_is_45_seconds(capsys, tmp_path):
    fake, cache = three(), tmp_path / "accounts.json"
    cached(capsys, fake, cache, "capacity", now=NOW)
    cached(capsys, fake, cache, "capacity", now=NOW + 45)
    assert len(fake.calls) == 2
    cached(capsys, fake, cache, "capacity", now=NOW + 46)
    assert len(fake.calls) == 4


def test_every_probe_shares_one_default_cache_file_under_the_home_folder(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    fake = three()
    for argv in (["capacity"], ["on-account", "1"], ["ready", "3"]):
        assert ap.main(["--cswap", CSWAP, *argv], run=fake, now=lambda: NOW) == 0
    capsys.readouterr()
    assert len(fake.calls) == 2
    folder = tmp_path / ".cache" / "watchwire-push"
    assert sorted(path.name for path in folder.iterdir()) == ["accounts.json", "accounts.json.lock"]
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_cache_that_cannot_be_written_says_the_cache_and_not_the_stamp(capsys, tmp_path):
    cache = tmp_path / "c" / "accounts.json"
    cache.mkdir(parents=True)
    assert cached(capsys, three(), cache, "capacity") == (2, "read failed: cannot write the cache\n")
    assert cached(capsys, three(), cache, "capacity", "--failed-read-ok") == (
        2, "read failed: cannot write the cache\n")


def test_a_cached_failure_keeps_its_reason(capsys, tmp_path):
    fake, cache = cswap(list_reply=(3, "")), tmp_path / "accounts.json"
    assert cached(capsys, fake, cache, "capacity") == (2, "read failed: cswap exited 3\n")
    assert cached(capsys, fake, cache, "on-account", "1") == (2, "read failed: cswap exited 3\n")
    assert cached(capsys, fake, cache, "capacity", "--failed-read-ok") == (
        3, "read failed: cswap exited 3; not judged\n")
    assert [tuple(argv[1:]) for argv, _ in fake.calls] == [LIST]


class TwoSwitchers(FakeCswap):
    """Answers as a working switcher at CSWAP and as a program that does not run anywhere else."""

    def __call__(self, argv, **kwargs):
        if argv[0] != CSWAP:
            self.calls.append((argv, kwargs))
            raise OSError("no such program")
        return super().__call__(argv, **kwargs)


def test_a_reading_is_kept_for_the_switcher_that_made_it(capsys, tmp_path):
    fake, cache = TwoSwitchers(three().replies), tmp_path / "accounts.json"
    wrong = "/wrong/bin/cswap"
    assert cached(capsys, fake, cache, "capacity", program=wrong) == (2, "read failed: cswap did not run\n")
    assert cached(capsys, fake, cache, "capacity")[0] == 0, "another switcher's failure was served"
    assert cached(capsys, fake, cache, "on-account", "1")[0] == 0
    assert [argv[0] for argv, _ in fake.calls] == [wrong] + [CSWAP] * 2
    assert cached(capsys, fake, cache, "capacity", program=wrong)[0] == 2, "another switcher's reading was served"
    assert len(fake.calls) == 4


class Clock:
    """time.monotonic for one test: each call answers the next tick, then the last one for ever."""

    def __init__(self, *ticks):
        self.ticks = list(ticks)

    def __call__(self):
        return self.ticks.pop(0) if len(self.ticks) > 1 else self.ticks[0]


def busy_then_free(times):
    """A flock that says the lock is held TIMES times, then gives it."""
    left = [times]

    def flock(fd, how):
        assert how == fcntl.LOCK_EX | fcntl.LOCK_NB, "the lock must be asked for without blocking"
        if left[0]:
            left[0] -= 1
            raise BlockingIOError(errno.EWOULDBLOCK, "held")

    return flock


def test_the_wait_for_the_lock_is_inside_the_one_budget(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(ap.fcntl, "flock", busy_then_free(2))
    monkeypatch.setattr(ap.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(ap.time, "monotonic", Clock(100.0, 103.0, 106.0, 107.0))
    fake = three()
    assert cached(capsys, fake, tmp_path / "accounts.json", "capacity")[0] == 0
    assert [kwargs["timeout"] for _, kwargs in fake.calls] == [1.0, 1.0]


def test_a_lock_that_stays_held_past_the_budget_is_a_missing_reading_and_starts_no_cswap(capsys, tmp_path,
                                                                                         monkeypatch):
    monkeypatch.setattr(ap.fcntl, "flock", busy_then_free(10 ** 6))
    monkeypatch.setattr(ap.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(ap.time, "monotonic", Clock(100.0, 104.0, 108.0))
    fake, cache = three(), tmp_path / "accounts.json"
    reason = "read failed: the shared reading was not ready in time"
    assert cached(capsys, fake, cache, "capacity") == (2, reason + "\n")
    monkeypatch.setattr(ap.time, "monotonic", Clock(100.0, 104.0, 108.0))
    assert cached(capsys, fake, cache, "capacity", "--failed-read-ok") == (3, reason + "; not judged\n")
    assert fake.calls == []


def test_a_real_lock_held_by_another_run_is_waited_for_and_not_read_around(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(ap, "BUDGET", 0.3)
    cache = tmp_path / "accounts.json"
    held = os.open(f"{cache}.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        fake, started = three(), time.monotonic()
        code, out = cached(capsys, fake, cache, "capacity")
        waited = time.monotonic() - started
    finally:
        os.close(held)
    assert (code, out) == (2, "read failed: the shared reading was not ready in time\n")
    assert fake.calls == [] and 0.3 <= waited < 5


def test_a_lock_the_system_refuses_is_a_failed_read_and_never_a_traceback(capsys, tmp_path, monkeypatch):
    def refused(fd, how):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(ap.fcntl, "flock", refused)
    fake, cache = three(), tmp_path / "accounts.json"
    assert cached(capsys, fake, cache, "capacity") == (2, "read failed: cannot take the cache lock\n")
    assert cached(capsys, fake, cache, "capacity", "--failed-read-ok") == (
        2, "read failed: cannot take the cache lock\n")
    assert fake.calls == []


def test_the_writer_never_follows_a_link_left_at_its_temporary_name(capsys, tmp_path):
    victim, stamp = tmp_path / "victim.txt", tmp_path / "shared" / "ready.json"
    victim.write_text("keep")
    stamp.parent.mkdir()
    os.symlink(victim, f"{stamp}.tmp")
    code, _ = probe(capsys, cswap(acct(1), acct(2)), "return-on-time", "2", "5", str(stamp))
    assert code == 0 and json.loads(stamp.read_text()) == {"since": NOW}
    assert victim.read_text() == "keep" and not stamp.is_symlink()
    assert not os.path.lexists(f"{stamp}.tmp")


def test_a_link_planted_after_the_cleanup_is_refused_and_never_followed(capsys, tmp_path, monkeypatch):
    victim, stamp = tmp_path / "victim.txt", tmp_path / "ready.json"
    victim.write_text("keep")
    os.symlink(victim, f"{stamp}.tmp")
    monkeypatch.setattr(ap.os, "unlink", lambda path: None)
    code, out = probe(capsys, cswap(acct(1), acct(2)), "return-on-time", "2", "5", str(stamp))
    assert (code, out) == (2, "read failed: cannot write the stamp\n")
    assert victim.read_text() == "keep" and not stamp.exists()


def test_the_writer_never_keeps_the_mode_of_a_file_left_at_its_temporary_name(capsys, tmp_path):
    stamp = tmp_path / "ready.json"
    leftover = tmp_path / "ready.json.tmp"
    leftover.write_text("old")
    leftover.chmod(0o666)
    code, _ = probe(capsys, cswap(acct(1), acct(2)), "return-on-time", "2", "5", str(stamp))
    assert code == 0 and stat.S_IMODE(stamp.stat().st_mode) == 0o600


def open_folder(tmp_path, monkeypatch, home="home"):
    """A stamp folder an older probe left open to other users, with a home folder beside it."""
    (tmp_path / "home").mkdir()
    (tmp_path / "home").chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / home))
    folder = tmp_path / "state"
    folder.mkdir()
    folder.chmod(0o755)
    return folder


def stamp_in(capsys, folder):
    """Run the probe that writes a stamp into folder; the folder's mode after, and whether the stamp is there."""
    stamp = folder / "ready.json"
    probe(capsys, cswap(acct(1), acct(2)), "return-on-time", "2", "5", str(stamp))
    return stat.S_IMODE(folder.stat().st_mode), stamp.exists()


def test_a_folder_that_is_already_there_is_closed_to_other_users(capsys, tmp_path, monkeypatch):
    assert stamp_in(capsys, open_folder(tmp_path, monkeypatch)) == (0o700, True)


def test_the_home_folder_keeps_its_mode_when_a_stamp_is_kept_in_it(capsys, tmp_path, monkeypatch):
    open_folder(tmp_path, monkeypatch)
    assert stamp_in(capsys, tmp_path / "home") == (0o755, True)


def test_a_folder_the_probe_makes_is_never_open_even_for_a_moment(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(ap.os, "chmod", lambda path, mode: None)
    assert stamp_in(capsys, tmp_path / "made") == (0o700, True)


def test_a_stale_account_that_is_not_ready_keeps_its_stamp(capsys, tmp_path):
    stamp = tmp_path / "ready.json"
    stamp.write_text('{"since": 300}')
    code, out = probe(capsys, cswap(acct(1), acct(2, usage=SPENT, age=9999)), "return-on-time", "2", "5", str(stamp))
    assert code == 2 and "usage is not fresh" in out
    assert json.loads(stamp.read_text()) == {"since": 300}


def test_a_folder_of_another_user_keeps_its_mode(capsys, tmp_path, monkeypatch):
    folder = open_folder(tmp_path, monkeypatch)
    uid = os.getuid()
    monkeypatch.setattr(ap.os, "getuid", lambda: uid + 1)
    assert stamp_in(capsys, folder) == (0o755, True)


def test_a_folder_is_closed_when_there_is_no_home_folder(capsys, tmp_path, monkeypatch):
    assert stamp_in(capsys, open_folder(tmp_path, monkeypatch, home="no-such-home")) == (0o700, True)


def test_a_stamp_folder_the_probe_makes_is_private(capsys, tmp_path):
    stamp = tmp_path / "made" / "ready.json"
    probe(capsys, cswap(acct(1), acct(2)), "return-on-time", "2", "5", str(stamp))
    assert stamp.exists() and stat.S_IMODE(stamp.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("there", [True, False])
def test_a_link_at_the_cache_lock_is_not_followed(capsys, tmp_path, there):
    victim, cache = tmp_path / "victim.txt", tmp_path / "accounts.json"
    if there:
        victim.write_text("keep")
        victim.chmod(0o644)
    os.symlink(victim, f"{cache}.lock")
    assert cached(capsys, three(), cache, "capacity") == (2, "read failed: cannot open the cache lock\n")
    if there:
        assert victim.read_text() == "keep" and stat.S_IMODE(victim.stat().st_mode) == 0o644
    else:
        assert not victim.exists()


def test_the_cache_lock_is_made_mode_600(capsys, tmp_path):
    cache = tmp_path / "accounts.json"
    cached(capsys, three(), cache, "capacity")
    assert stat.S_IMODE(os.stat(f"{cache}.lock").st_mode) == 0o600


@pytest.mark.parametrize("before,after", [(0o2775, 0o2700), (0o1777, 0o1700), (0o755, 0o700)])
def test_closing_a_folder_keeps_its_special_bits(capsys, tmp_path, monkeypatch, before, after):
    folder = open_folder(tmp_path, monkeypatch)
    os.chown(folder, -1, os.getgid())
    folder.chmod(before)
    assert stat.S_IMODE(folder.stat().st_mode) == before
    assert stamp_in(capsys, folder) == (after, True)


@pytest.mark.parametrize("path", ["ready.json", "./ready.json"])
def test_a_stamp_path_with_no_folder_leaves_the_current_folder_alone(capsys, tmp_path, monkeypatch, path):
    folder = open_folder(tmp_path, monkeypatch)
    monkeypatch.chdir(folder)
    probe(capsys, cswap(acct(1), acct(2)), "return-on-time", "2", "5", path)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    assert stat.S_IMODE((folder / "ready.json").stat().st_mode) == 0o600
