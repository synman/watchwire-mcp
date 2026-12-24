import datetime
import importlib.util
import json
import stat
import subprocess
import sys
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
THRESHOLD = ("config", "get", "autoswitch.threshold")
WEEKLY = ("config", "get", "autoswitch.weeklyThreshold")
MODEL = ("config", "get", "autoswitch.model")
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


def cswap(*accounts, active=1, threshold="90", weekly="(none)", model="(none)", list_reply=None):
    return FakeCswap({LIST: list_reply or (0, listing(*accounts, active=active)),
                      THRESHOLD: (0, threshold + "\n"), WEEKLY: (0, weekly + "\n"),
                      MODEL: (0, model + "\n")})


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
    ((acct(1, usage=scoped_usage(99.0)),), {"model": "(none)"}, 0),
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
    for setting in settings:
        fake.replies[setting] = (1, "")
    return fake


@pytest.mark.parametrize("setting,options,code", [
    (THRESHOLD, [], 2), (THRESHOLD, ["--line", "90"], 0),
    (WEEKLY, [], 2), (WEEKLY, ["--weekly-line", "90"], 0),
    (MODEL, [], 2), (MODEL, ["--models", "all"], 0),
], ids=["line-needed", "line-replaced", "weekly-needed", "weekly-replaced", "models-needed", "models-replaced"])
def test_a_setting_that_cannot_be_read_fails_only_a_run_that_needs_it(capsys, setting, options, code):
    got, out = probe(capsys, failing(cswap(acct(1)), setting), "capacity", *options)
    assert got == code
    assert code == 0 or out.startswith(f"read failed: the {'.'.join(setting[2:])} setting")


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


def test_a_whole_cycle_of_probes_starts_cswap_four_times(capsys, tmp_path):
    fake = three()
    _, codes = cycle(capsys, fake, tmp_path)
    assert [tuple(argv[1:]) for argv, _ in fake.calls] == [LIST, THRESHOLD, WEEKLY, MODEL]
    assert codes == [0, 1, 1, 0, 1, 0, 0, 0, 0, 0, 0]


def test_the_next_cycle_reads_cswap_again_once_the_reading_is_old(capsys, tmp_path):
    fake = three()
    cycle(capsys, fake, tmp_path, now=NOW_DATE)
    cycle(capsys, fake, tmp_path, now=NOW_DATE + 45)
    assert len(fake.calls) == 4
    cycle(capsys, fake, tmp_path, now=NOW_DATE + 46)
    assert len(fake.calls) == 8
    cycle(capsys, fake, tmp_path, now=NOW_DATE + 40)
    assert len(fake.calls) == 12, "a reading stamped in the future is not trusted"


def test_a_failed_reading_costs_one_start_and_fails_every_probe_of_the_cycle(capsys, tmp_path):
    fake = cswap(list_reply=(1, ""))
    _, codes = cycle(capsys, fake, tmp_path)
    assert [tuple(argv[1:]) for argv, _ in fake.calls] == [LIST]
    assert codes == [2] * len(CYCLE)
    fake.replies[LIST] = (0, listing(acct(1), acct(2), acct(3)))
    _, codes = cycle(capsys, fake, tmp_path, now=NOW_DATE + 46)
    assert len(fake.calls) == 5 and 2 not in codes


def test_cache_age_zero_reads_cswap_on_every_run_and_writes_no_file(capsys, tmp_path):
    fake = three()
    cache, _ = cycle(capsys, fake, tmp_path, age="0")
    assert len(fake.calls) == 4 * len(CYCLE)
    assert not cache.parent.exists()


def test_the_cache_file_is_private_and_holds_no_name(capsys, tmp_path):
    cache, _ = cycle(capsys, three(), tmp_path)
    text = cache.read_text()
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert stat.S_IMODE((cache.parent / "accounts.json.lock").stat().st_mode) == 0o600
    for banned in ("@", "Example Org", "org-0001", "email", "organization"):
        assert banned not in text
    assert json.loads(text)["at"] == NOW_DATE


WHOLE = {"at": NOW_DATE, "active": 1, "accounts": [acct(1)],
         "settings": {"threshold": "90", "weekly": "(none)", "model": "(none)"}}
BROKEN = {"not-json": "garbage", "a-list": [], "at-not-a-number": dict(WHOLE, at=True),
          "failed-not-text": {"at": NOW_DATE, "failed": 7}, "account-not-an-object": dict(WHOLE, accounts=[1]),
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
    assert len(fake.calls) == 4


def test_a_cached_reading_ages_while_it_waits(capsys, tmp_path):
    fake = cswap(acct(1, age=1790))
    cache = str(tmp_path / "accounts.json")
    run = lambda now: ap.main(["--cswap", CSWAP, "--cache", cache, "ready", "1"], run=fake, now=lambda: now)
    assert run(NOW) == 0
    assert run(NOW + 10) == 0
    assert run(NOW + 11) == 2
    assert "usage is not fresh" in capsys.readouterr().out
    assert len(fake.calls) == 4


def test_a_cache_that_cannot_be_written_is_a_failed_read(capsys, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    code = ap.main(["--cswap", CSWAP, "--cache", str(blocker / "accounts.json"), "capacity"], run=three(),
                   now=lambda: NOW)
    assert code == 2 and capsys.readouterr().out.startswith("read failed: cannot open the cache lock")


def test_every_cswap_call_of_one_reading_shares_the_budget(capsys, monkeypatch):
    ticks = iter([100.0, 100.0, 103.0, 106.0, 120.0])
    monkeypatch.setattr(ap.time, "monotonic", lambda: next(ticks))
    fake = three()
    probe(capsys, fake, "capacity")
    assert [kwargs["timeout"] for _, kwargs in fake.calls] == [8.0, 5.0, 2.0, 0.1]
    assert ap.BUDGET == 8


@pytest.mark.parametrize("argv,code,reason", [
    (["capacity"], 0, "read failed: cswap exited 1; not judged"),
    (["return-on-time", "2", "5", "STAMP"], 0, "read failed: cswap exited 1; not judged"),
    (["bogus"], 2, ""),
])
def test_failed_read_ok_turns_only_a_failed_read_into_healthy(capsys, tmp_path, argv, code, reason):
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
  *) echo "(none)" ;;
esac
"""


def test_probes_running_at_once_share_one_reading(tmp_path):
    """Six real probe processes at once, as a pusher runs them: one takes the lock and reads, the rest wait."""
    log, answer, fake = tmp_path / "starts.log", tmp_path / "answer.json", tmp_path / "cswap"
    answer.write_text(listing(acct(1), acct(2, usage=SPENT), acct(3)))
    fake.write_text(FAKE_CSWAP.format(log=log, answer=answer))
    fake.chmod(0o700)
    argv = [sys.executable, str(SCRIPT), "--cswap", str(fake), "--cache", str(tmp_path / "c" / "accounts.json"),
            "--line", "90"]
    verbs = [["ready", "1"], ["ready", "2"], ["ready", "3"], ["capacity"], ["on-account", "1"], ["will-last"]]
    procs = [subprocess.Popen(argv + verb, stdout=subprocess.PIPE, text=True) for verb in verbs]
    codes = [proc.wait(timeout=30) for proc in procs]
    for proc in procs:
        proc.stdout.close()
    assert codes == [0, 1, 0, 0, 0, 0]
    assert sorted(log.read_text().splitlines()) == sorted([
        "config get autoswitch.model", "config get autoswitch.threshold", "config get autoswitch.weeklyThreshold",
        "list --json"])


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
], ids=["all-fine", "status-not-ok", "login-inside-window", "login-unparseable", "no-login-passes",
        "disabled-status-not-judged", "disabled-login-not-judged", "disabled-login-not-parsed",
        "disabled-false-is-judged", "unreadable-login-after-a-bad-status",
        "unreadable-login-after-a-near-login"])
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
