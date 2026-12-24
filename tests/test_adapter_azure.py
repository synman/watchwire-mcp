"""The azure adapter: read-only command validation, predicates, background runs and failure safety."""

import json
import logging
import re
import subprocess

import pytest

from watchwire_mcp import availability, engine
from watchwire_mcp.adapters import azure

MODEL = ["cognitiveservices", "model", "list", "--location", "eastus2", "--query",
         "[?model.name=='m'].model.name"]


def target(kind="appears", az=None, **extra):
    predicate = {"kind": kind}
    if "value" in extra:
        predicate["value"] = extra.pop("value")
    return dict({"check": "c1", "az": [MODEL] if az is None else az, "predicate": predicate}, **extra)


@pytest.fixture(autouse=True)
def clean_state():
    azure._STATE.clear()
    yield
    azure._STATE.clear()


def inline(refresh, key, call, tgt):
    refresh(key, call, tgt)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def poll(call, tgt, clock):
    """One poll: the run a poll starts finishes at once, so the next poll reads it."""
    return azure.snapshot(call, tgt, clock=clock, start=inline)


def answers(*values):
    queue = list(values)

    def call(tool, args):
        value = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(value, Exception):
            raise value
        return value
    return call


# validation: read-only is enforced

@pytest.mark.parametrize("argv", [
    MODEL,
    ["resource", "show", "--ids", "/subscriptions/x"],
    ["vm", "get-instance-view", "--name", "n", "--resource-group", "g"],
    ["monitor", "metrics", "list-definitions", "--resource", "r"],
    ["graph", "query", "-q", "Resources | count"],
    ["rest", "--method", "get", "--url", "https://management.azure.com/subscriptions/x?api-version=1"],
    ["rest", "-m", "GET", "-u", "https://management.azure.com/x", "--query", "value"],
    ["group", "list", "--subscription", "s", "--query", "[].name", "--tag", "env=prod"],
    ["monitor", "metrics", "list", "--resource", "r", "--metric", "m", "--interval", "PT1H"],
])
def test_read_commands_are_accepted(argv):
    azure.validate(target(az=[argv]))


@pytest.mark.parametrize("argv,text", [
    (["group", "delete", "--name", "g"], "must be read-only"),
    (["vm", "start", "--name", "n"], "must be read-only"),
    (["deployment", "group", "create"], "must be read-only"),
    (["storage", "account", "keys", "list"], "may not read a credential"),
    (["keyvault", "secret", "show", "--name", "s"], "group not allowed: keyvault"),
    (["account", "get-access-token"], "group not allowed: account"),
    (["aks", "get-credentials", "-n", "c"], "may not read a credential"),
    (["webapp", "config", "appsettings", "list"], "may not read a credential"),
    (["login"], "group not allowed: login"),
    (["az", "group", "list"], "leave az out"),
    (["group", "list", "--debug"], "flag not allowed: --debug"),
    (["group", "list", "-o", "tsv"], "flag not allowed: -o"),
    (["group", "list", "--output=tsv"], "flag not allowed: --output"),
    (["group", "list", "--tag", "@/etc/passwd"], "token not allowed"),
    (["group", "list", "--query=@/etc/passwd"], "token not allowed"),
    (["group", "list", "--deb"], "flag not allowed: --deb"),
    (["group", "list", "--out", "tsv"], "flag not allowed: --out"),
    (["storage", "blob", "list", "--account-name", "a", "--account-key", "v"],
     "may not carry a credential: --account-key"),
    (["storage", "blob", "list", "--account-k", "v"], "may not carry a credential: --account-k"),
    (["storage", "blob", "list", "--sas-token=v"], "may not carry a credential: --sas-token"),
    (["storage", "blob", "list", "--connection-string", "v"], "may not carry a credential"),
    (["sql", "db", "list", "-p", "v"], "may not carry a credential: -p"),
    (["sql", "db", "list", "--admin-password", "v"], "may not carry a credential: --admin-password"),
    (["rest", "--method", "get", "--url", "https://u:p@management.azure.com/x"],
     "url must be https://"),
    (["--version"], "must start with a command name"),
    (["rest", "--url", "https://management.azure.com/x"], "must say --method get"),
    (["rest", "--method", "post", "--url", "https://management.azure.com/x"], "must say --method get"),
    (["rest", "--method", "get", "--method", "delete", "--url", "https://management.azure.com/x"],
     "flag given twice"),
    (["rest", "--method", "get", "--url", "https://management.azure.com/x", "--body", "{}"],
     "rest flag not allowed: --body"),
    (["rest", "--method", "get", "--url", "https://management.azure.com/x", "--b", "{}"],
     "rest flag not allowed: --b"),
    (["rest", "--method", "get", "--url", "https://management.azure.com/x", "--resource", "r"],
     "rest flag not allowed: --resource"),
    (["rest", "--method", "get", "--url", "https://evil.example.test/x"], "url must be https://"),
    (["rest", "--method", "get", "--url", "https://management.azure.com@evil.example.test/x"],
     "url must be https://"),
    (["rest", "--method", "get", "--url", "http://management.azure.com/x"], "url must be https://"),
    (["rest", "--method", "get", "--url", "https://management.azure.com/x/listKeys"],
     "may not read a credential"),
    ([], "must be a list of 1 to"),
    (["group", 5], "must be a list of 1 to"),
])
def test_other_commands_are_refused(argv, text):
    with pytest.raises(ValueError, match=text.replace("(", r"\(")):
        azure.validate(target(az=[argv]))


@pytest.mark.parametrize("tgt,text", [
    (target(az=[]), "az must be a list of 1 to 5"),
    (target(az=[MODEL] * 6), "az must be a list of 1 to 5"),
    (dict(target(), check="bad name"), "check must be"),
    (dict(target(), predicate={"kind": "nope"}), "predicate kind must be"),
    (dict(target(), predicate={"kind": "appears", "value": 1}), "takes only kind"),
    (target("above"), "value must be a number"),
    (target("above", value=True), "value must be a number"),
    (target("below", value=1, az=[MODEL, MODEL]), "exactly one command"),
    (target(interval=299), "interval must be an integer 300 to 86400"),
    (target(interval=86401), "interval must be an integer 300 to 86400"),
    (target(interval=True), "interval must be an integer"),
])
def test_bad_targets_are_refused(tgt, text):
    with pytest.raises(ValueError, match=text):
        azure.validate(tgt)


def test_documented_examples_validate():
    azure.validate(target("appears", az=[["cognitiveservices", "model", "list", "--location", "r",
                                           "--query", "[?model.name=='m'].model.name"]]))
    azure.validate(target("above", value=90, az=[["cognitiveservices", "usage", "list", "--location",
                                                  "r", "--query",
                                                  "[?name.value=='q'].currentValue | [0]"]]))
    azure.validate(target("changes", az=[["rest", "--method", "get", "--url",
                                          "https://management.azure.com/subscriptions/s/providers/"
                                          "Microsoft.ResourceHealth/availabilityStatuses/current"
                                          "?api-version=2023-07-01-preview", "--query",
                                          "properties.availabilityState"]]))


# default_call: no shell, fixed flags, failures are errors

class Done:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def test_default_call_runs_az_without_a_shell(monkeypatch):
    monkeypatch.setattr(azure, "az_path", lambda: "/bin/az-test")
    seen = {}

    def run(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        return Done(stdout='["m"]')
    assert azure.default_call("az", {"argv": MODEL}, run=run) == ["m"]
    assert seen["argv"] == ["/bin/az-test"] + MODEL + ["--output", "json", "--only-show-errors"]
    assert "shell" not in seen["kwargs"]
    assert seen["kwargs"]["timeout"] == azure.TIMEOUT
    assert seen["kwargs"]["stdin"] == subprocess.DEVNULL


def test_default_call_revalidates_the_command(monkeypatch):
    monkeypatch.setattr(azure, "az_path", lambda: "/bin/az-test")
    with pytest.raises(ValueError, match="must be read-only"):
        azure.default_call("az", {"argv": ["group", "delete"]}, run=lambda *a, **k: Done())


@pytest.mark.parametrize("done,text", [
    (Done(1, stderr="\nERROR: Please run 'az login' to setup account.\nmore"),
     "az exit 1: ERROR: Please run 'az login' to setup account."),
    (Done(0, stdout="not json"), "az output is not JSON"),
    (Done(0, stdout="x" * (azure.MAX_OUTPUT + 1)), "az output over"),
])
def test_default_call_failures_raise(monkeypatch, done, text):
    monkeypatch.setattr(azure, "az_path", lambda: "/bin/az-test")
    with pytest.raises(RuntimeError, match=text):
        azure.default_call("az", {"argv": MODEL}, run=lambda *a, **k: done)


def test_default_call_timeout_and_missing_binary(monkeypatch):
    monkeypatch.setattr(azure, "az_path", lambda: None)
    with pytest.raises(RuntimeError, match="az is not installed"):
        azure.default_call("az", {"argv": MODEL})
    monkeypatch.setattr(azure, "az_path", lambda: "/bin/az-test")

    def slow(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 120)
    with pytest.raises(RuntimeError, match="az timed out after 120 s"):
        azure.default_call("az", {"argv": MODEL}, run=slow)


def test_default_call_throttle_is_a_429_the_engine_stops_on(monkeypatch):
    monkeypatch.setattr(azure, "az_path", lambda: "/bin/az-test")
    with pytest.raises(azure.Throttled) as caught:
        azure.default_call("az", {"argv": MODEL},
                           run=lambda *a, **k: Done(1, stderr="(TooManyRequests) slow down"))
    assert engine.is_429(caught.value)


def test_a_429_inside_an_id_is_a_plain_failure_not_a_throttle(monkeypatch):
    monkeypatch.setattr(azure, "az_path", lambda: "/bin/az-test")
    stderr = "ERROR: AADSTS700082: token expired. Trace ID: 00000000-4290-4429-8429-00429b429c42"
    with pytest.raises(RuntimeError) as caught:
        azure.default_call("az", {"argv": MODEL}, run=lambda *a, **k: Done(1, stderr=stderr))
    assert not isinstance(caught.value, azure.Throttled)
    assert not engine.is_429(caught.value)


@pytest.mark.parametrize("stderr", ["(TooManyRequests) slow down", "ERROR: status code 429",
                                    "HTTP/1.1 429", "Too Many Requests"])
def test_real_throttle_texts_are_throttles(monkeypatch, stderr):
    monkeypatch.setattr(azure, "az_path", lambda: "/bin/az-test")
    with pytest.raises(azure.Throttled):
        azure.default_call("az", {"argv": MODEL}, run=lambda *a, **k: Done(1, stderr=stderr))


def test_empty_output_is_none(monkeypatch):
    monkeypatch.setattr(azure, "az_path", lambda: "/bin/az-test")
    assert azure.default_call("az", {"argv": MODEL}, run=lambda *a, **k: Done(stdout="\n")) is None


# predicates

@pytest.mark.parametrize("kind,values,holds", [
    ("appears", [[]], False), ("appears", [["m"]], True), ("appears", [[], ["m"]], True),
    ("appears", [None, "", {}], False),
    ("disappears", [[]], True), ("disappears", [["m"]], False), ("disappears", [[], ["m"]], False),
])
def test_presence_predicates(kind, values, holds):
    assert azure.evaluate(values, {"kind": kind})[0] is holds


@pytest.mark.parametrize("kind,value,limit,holds", [
    ("above", 91, 90, True), ("above", 90, 90, False), ("below", 5, 10, True),
    ("below", 10, 10, False), ("above", [91], 90, True), ("above", 90.5, 90, True),
])
def test_threshold_predicates(kind, value, limit, holds):
    assert azure.evaluate([value], {"kind": kind, "value": limit})[0] is holds


@pytest.mark.parametrize("value", ["91", None, [1, 2], True, {"n": 1}])
def test_threshold_needs_a_number(value):
    with pytest.raises(RuntimeError, match="az value is not a number"):
        azure.evaluate([value], {"kind": "above", "value": 1})


def test_changes_digest_follows_the_value():
    one = azure.evaluate([{"a": 1, "b": 2}], {"kind": "changes"})
    same = azure.evaluate([{"b": 2, "a": 1}], {"kind": "changes"})
    other = azure.evaluate([{"a": 1, "b": 3}], {"kind": "changes"})
    assert one[0] is None and one[1] == same[1] and one[1] != other[1]


# snapshot: a poll never waits, runs follow the interval

def test_first_poll_is_pending_and_starts_one_run():
    clock, started = Clock(), []
    snap = azure.snapshot(answers(["m"]), target(), clock=clock,
                          start=lambda *args: started.append(args))
    assert snap["ready"] is False and snap["holds"] is None and snap["failing"] is False
    azure.snapshot(answers(["m"]), target(), clock=clock, start=lambda *args: started.append(args))
    assert len(started) == 1


def test_a_run_still_going_is_not_started_twice():
    clock, started = Clock(), []
    tgt = target(interval=300)
    azure.snapshot(answers([]), tgt, clock=clock, start=lambda *args: started.append(args))
    clock.now += 300
    azure.snapshot(answers([]), tgt, clock=clock, start=lambda *args: started.append(args))
    assert len(started) == 1
    inline(*started[0])
    clock.now += 300
    azure.snapshot(answers([]), tgt, clock=clock, start=lambda *args: started.append(args))
    assert len(started) == 2


def test_runs_follow_the_interval():
    clock, calls = Clock(), []

    def call(tool, args):
        calls.append(args["argv"])
        return []
    tgt = target(interval=600)
    poll(call, tgt, clock)
    clock.now += 599
    poll(call, tgt, clock)
    assert len(calls) == 1
    clock.now += 1
    poll(call, tgt, clock)
    assert len(calls) == 2


def test_real_thread_run_lands(monkeypatch):
    clock = Clock()
    azure.snapshot(answers(["m"]), target(), clock=clock)
    for thread in __import__("threading").enumerate():
        if thread.name == "azure-check":
            thread.join(5)
    snap = azure.snapshot(answers(["m"]), target(), clock=clock)
    assert snap["ready"] is True and snap["holds"] is True


# engine: edges only, failure is never arrival

def run_engine(call, tgt, clock, rounds, step=3600):
    watches = {"w1": {"source": "azure", "owner": "a@node-b", "cursor": None,
                      "target": tgt}}
    out, last, fails = [], {}, {}

    def get_call(adapter):
        return call
    real = azure.snapshot
    try:
        azure.snapshot = lambda c, t: real(c, t, clock=clock, start=inline)
        for _ in range(rounds):
            lines, cursors = engine.poll_watches(watches, get_call, int(clock.now), last, fails=fails)
            for cursor in cursors:
                payload = engine.decode(cursor.split(" ", 2)[2])
                watches["w1"]["cursor"] = payload["cursor"]
                if payload.get("stopped"):
                    watches["w1"]["stopped"] = payload["stopped"]
            out.append(lines)
            clock.now += step
    finally:
        azure.snapshot = real
    return out, watches["w1"]


def test_appears_wakes_on_the_edge_only():
    out, _ = run_engine(answers([], [], ["m"], ["m"], []), target(), Clock(), 7)
    assert out == [[], [], [],
                   ['NEW w1 src=azure :: Azure check c1: now appears, value ["m"]'],
                   [], ["NEW w1 src=azure :: Azure check c1: no longer appears, value []"], []]


def test_a_watch_added_while_it_holds_arms_silently():
    out, _ = run_engine(answers(["m"]), target(), Clock(), 4)
    assert out == [[], [], [], []]


def test_changes_wakes_once_per_change():
    out, _ = run_engine(answers("Available", "Available", "Degraded", "Degraded"),
                        target("changes"), Clock(), 6)
    assert out == [[], [], [], ["NEW w1 src=azure :: Azure check c1: changed, value Degraded"],
                   [], []]


def test_threshold_wakes_on_crossing():
    out, _ = run_engine(answers(10, 95, 96, 20), target("above", value=90), Clock(), 6)
    assert out == [[], [], ["NEW w1 src=azure :: Azure check c1: now above 90, value 95"], [],
                   ["NEW w1 src=azure :: Azure check c1: no longer above 90, value 20"], []]


def test_an_error_is_never_arrival_and_three_wake_once():
    boom = RuntimeError("az exit 1: ERROR: Please run 'az login'")
    out, watch = run_engine(answers([], boom, boom, boom, boom, ["m"], ["m"]), target(), Clock(), 9)
    assert out == [[], [], [], [],
                   ["NEW w1 src=azure :: Azure check c1 failing: az exit 1: ERROR: Please run 'az login'"],
                   [],
                   ["NEW w1 src=azure :: Azure check c1 reading again",
                    'NEW w1 src=azure :: Azure check c1: now appears, value ["m"]'],
                   [], []]
    assert "stopped" not in watch


def test_errors_from_the_start_never_report_arrival():
    boom = RuntimeError("az exit 1: boom")
    out, watch = run_engine(answers(boom), target(), Clock(), 6)
    assert [line for lines in out for line in lines] == [
        "NEW w1 src=azure :: Azure check c1 failing: az exit 1: boom"]
    assert watch["cursor"]["holds"] is None


def test_a_non_number_for_a_threshold_is_a_failure_not_a_wake():
    out, _ = run_engine(answers(10, "n/a", "n/a", "n/a", 10), target("above", value=5), Clock(), 7)
    lines = [line for round_lines in out for line in round_lines]
    assert lines == ["NEW w1 src=azure :: Azure check c1 failing: az value is not a number; "
                     "narrow it with --query",
                     "NEW w1 src=azure :: Azure check c1 reading again"]


def test_a_throttle_stops_the_watch():
    out, watch = run_engine(answers([], azure.Throttled("status 429 from az: slow down")),
                            target(), Clock(), 4)
    assert ["STOPPED w1 src=azure :: rate limited (429), not retried"] in out
    assert watch["stopped"] == "429"


def test_a_restart_keeps_the_last_good_answer():
    clock = Clock()
    tgt = target()
    out, watch = run_engine(answers(["m"]), tgt, clock, 3)
    cursor = watch["cursor"]
    assert cursor["holds"] is True and cursor["value"] is None
    azure._STATE.clear()
    pending = azure.snapshot(answers(["m"]), tgt, clock=clock, start=lambda *args: None)
    assert azure.diff(cursor, pending) == []
    assert azure.advance(cursor, pending)["holds"] is True


# availability and registration

@pytest.mark.real_availability
def test_azure_needs_az(monkeypatch, tmp_path):
    monkeypatch.delenv("WATCHWIRE_AZ_BIN", raising=False)
    monkeypatch.setattr(availability.shutil, "which", lambda name: None)
    assert availability.unavailable("azure") == "az is not installed"
    monkeypatch.setattr(availability.shutil, "which", lambda name: "/usr/bin/az")
    assert availability.unavailable("azure") is None
    binary = tmp_path / "az"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setattr(availability.shutil, "which", lambda name: None)
    monkeypatch.setenv("WATCHWIRE_AZ_BIN", str(binary))
    assert availability.unavailable("azure") is None
    monkeypatch.setenv("WATCHWIRE_AZ_BIN", str(tmp_path / "missing"))
    assert availability.unavailable("azure") == "az is not installed"


def test_adapter_contract():
    assert azure.SOURCE == "azure" and azure.MOUNT is None
    assert engine.load("azure") is azure
    assert json.dumps(azure.snapshot(answers([]), target(), start=lambda *args: None))


# expr: a compound predicate over the commands' answers

USAGE = ["cognitiveservices", "usage", "list", "--location", "r", "--query", "[0].currentValue"]
LIMIT = ["cognitiveservices", "usage", "list", "--location", "r", "--query", "[0].limit"]


def expr(when, commands=2):
    return {"check": "c1", "az": [USAGE, LIMIT, MODEL][:commands],
            "predicate": {"kind": "expr", "when": when}}


@pytest.mark.parametrize("when,values,holds", [
    ("a * 100 / b > 80", [81, 100], True),
    ("a * 100 / b > 80", [80, 100], False),
    ("a / b >= 0.5 and b > 10", [5, 10], False),
    ("a / b >= 0.5 and b > 10", [50, 100], True),
    ("a > 90 or b < 5", [10, 4], True),
    ("not a > b", [1, 2], True),
    ("a - b == 0", [7, 7], True),
    ("a != b", [7, 7], False),
    ("a == 'Succeeded' and b > 3", ["Succeeded", 4], True),
    ("a == 'Succeeded' and b > 3", ["Failed", 4], False),
    ("a != 'Succeeded'", ["Failed", 0], True),
    ("a == 1", ["1", 0], False),
    ("a != 1", ["1", 0], True),
    ("0 < a < b", [5, 10], True),
    ("0 < a < b", [10, 10], False),
    ("-a < b", [[3], [1]], True),
    ("a + b * 2 == 7", [1, 3], True),
    ("(a + b) * 2 == 8", [1, 3], True),
])
def test_expr_evaluates(when, values, holds):
    azure.validate(expr(when))
    assert azure.evaluate(values, {"kind": "expr", "when": when})[0] is holds


@pytest.mark.parametrize("when,text", [
    ("a + b", "must be a comparison"),
    ("a", "must be a comparison"),
    ("a > 1 and b", "must be a comparison"),
    ("c > 1", "name must be one of a, b: c"),
    ("__import__('os').system('x') > 1", "not allowed: Call"),
    ("a.real > 1", "not allowed: Attribute"),
    ("a[0] > 1", "not allowed: Subscript"),
    ("a ** 99 > 1", "operator that is not allowed"),
    ("a % 2 == 0", "operator that is not allowed"),
    ("a in b", "operator that is not allowed"),
    ("a is b", "operator that is not allowed"),
    ("~a > 1", "operator that is not allowed"),
    ("(a if b else 1) > 1", "not allowed: IfExp"),
    ("[a] == [b]", "not allowed: List"),
    ("(lambda: 1)() > 0", "not allowed"),
    ("a > True", "not a number or a string"),
    ("a > None", "not a number or a string"),
    ("a >", "does not parse"),
    ("", "must be 1 to 200 characters"),
    ("a > 1 " + "and a > 1 " * 30, "must be 1 to 200 characters"),
    ("a>1 and " * 20 + "a>1", "is too long"),
    (5, "must be 1 to 200 characters"),
])
def test_bad_expr_is_refused(when, text):
    with pytest.raises(ValueError, match=text):
        azure.validate(expr(when))


def test_expr_takes_only_kind_and_when():
    with pytest.raises(ValueError, match="expr takes only kind and when"):
        azure.validate(dict(expr("a > 1"), predicate={"kind": "expr", "when": "a > 1", "value": 2}))
    with pytest.raises(ValueError, match="expr takes only kind and when"):
        azure.validate(dict(expr("a > 1"), predicate={"kind": "expr"}))


@pytest.mark.parametrize("when,values,text", [
    ("a / b > 1", [1, 0], "divides by zero"),
    ("a * 2 > 1", ["x", 1], "arithmetic on a value that is not a number"),
    ("a > b", ["x", 1], "orders a value that is not a number"),
    ("a > 1", [None, 1], "not a number or a string"),
    ("a > 1", [[1, 2], 1], "not a number or a string"),
    ("a > 1", [True, 1], "not a number or a string"),
    ("-a > 1", ["x", 1], "arithmetic on a value that is not a number"),
])
def test_expr_run_errors_are_failures(when, values, text):
    with pytest.raises(RuntimeError, match=text):
        azure.evaluate(values, {"kind": "expr", "when": when})


def test_expr_wakes_on_the_edge_with_both_values():
    values = iter([50, 100, 50, 100, 85, 100, 85, 100, 60, 100, 60, 100])
    out, _ = run_engine(lambda tool, args: next(values), expr("a * 100 / b > 80"), Clock(), 7)
    assert out == [[], [], [],
                   ["NEW w1 src=azure :: Azure check c1: now expr a * 100 / b > 80, value [85, 100]"],
                   [],
                   ["NEW w1 src=azure :: Azure check c1: no longer expr a * 100 / b > 80, "
                    "value [60, 100]"], []]


def test_expr_division_by_zero_is_never_arrival():
    values = iter([1, 0] * 10)
    out, watch = run_engine(lambda tool, args: next(values), expr("a / b > 0"), Clock(), 6)
    assert [line for lines in out for line in lines] == [
        "NEW w1 src=azure :: Azure check c1 failing: azure expr divides by zero"]
    assert watch["cursor"]["holds"] is None


LOGGER = "watchwire_mcp.adapters.azure"


def test_a_good_run_logs_one_info_line_without_the_answer(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    tgt = target(az=[["vm", "list"], ["disk", "list"]], predicate={"kind": "appears"})
    azure.snapshot(lambda tool, args: ["answer-text-never-logged"], tgt, start=inline)
    records = [r for r in caplog.records if r.name == LOGGER]
    assert [r.levelno for r in records] == [logging.INFO]
    assert re.fullmatch(r"azure check ok check=c1 commands=2 holds=True ms=\d+",
                        records[0].getMessage())
    assert "answer-text-never-logged" not in caplog.text


def test_a_failed_run_logs_one_warning_with_the_kind_and_never_the_error_text(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    tgt = target()

    def call(tool, args):
        raise RuntimeError("az exit 1: stderr-text-never-logged")

    clock = Clock()
    for _ in range(2):
        azure.snapshot(call, tgt, clock=clock, start=inline)
        clock.now += 3600
    records = [r for r in caplog.records if r.name == LOGGER]
    assert [r.levelno for r in records] == [logging.WARNING, logging.WARNING]
    assert [re.sub(r"ms=\d+", "ms=N", r.getMessage()) for r in records] == [
        "azure check failed check=c1 error=RuntimeError fails=1 ms=N",
        "azure check failed check=c1 error=RuntimeError fails=2 ms=N"]
    assert "stderr-text-never-logged" not in caplog.text


def test_a_throttled_run_logs_one_warning_without_the_error_text(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    tgt = target()

    def call(tool, args):
        raise azure.Throttled("status 429 from az: throttle-text-never-logged")

    azure.snapshot(call, tgt, start=inline)
    records = [r for r in caplog.records if r.name == LOGGER]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert re.fullmatch(r"azure check throttled check=c1 ms=\d+", records[0].getMessage())
    assert "throttle-text-never-logged" not in caplog.text


@pytest.mark.parametrize("bad", ["zz name", "zz\nname", "zz" + "a" * 63])
def test_a_bad_check_name_logs_invalid_and_never_the_name(caplog, bad):
    """validate refuses such a name before any run, so this drives the log site directly."""
    caplog.set_level(logging.INFO, logger=LOGGER)
    tgt = target(check=bad)
    key = azure._key(tgt)
    azure._STATE[key] = {"fails": 0, "error": None, "running": True}

    def call(tool, args):
        raise RuntimeError("boom")

    azure._refresh(key, call, tgt)
    records = [r for r in caplog.records if r.name == LOGGER]
    assert [re.sub(r"ms=\d+", "ms=N", r.getMessage()) for r in records] == [
        "azure check failed check=<invalid> error=RuntimeError fails=1 ms=N"]
    assert "zz" not in caplog.text


def test_the_guide_claims_about_refusals_hold():
    azure.validate({"check": "model-in-region", "interval": 900, "predicate": {"kind": "appears"},
                    "az": [["cognitiveservices", "model", "list", "--location", "r",
                            "--query", "[?model.name=='m'].model.name"]]})
    azure.validate(target(az=[["vm", "list"], ["disk", "list"]],
                          predicate={"kind": "expr", "when": "a / b > 0.8"}))
    for interval in (299, 86401, 900.5):
        with pytest.raises(ValueError, match="azure interval must be an integer 300 to 86400 seconds"):
            azure.validate(target(interval=interval))
    for argv, text in (
            (["storage", "account", "keys", "list"], "azure command may not read a credential"),
            (["keyvault", "secret", "show"], "azure command group not allowed: keyvault"),
            (["keyvault", "secret", "show", "--out", "table"], "azure command flag not allowed: --out"),
            (["keyvault", "secret", "show", "--account-key", "k", "--out", "table"],
             "azure command may not carry a credential: --account-key"),
            (["vm", "start"], r"azure command must be read-only .*: vm start")):
        with pytest.raises(ValueError, match=text):
            azure.validate(target(az=[argv]))


@pytest.mark.parametrize("flag, text", [
    ("-otsv", "azure command flag not allowed: -otsv"),
    ("-f/tmp/x", "azure command flag not allowed: -f/tmp/x"),
    ("-pVALUE", "azure command may not carry a credential: -pVALUE"),
])
def test_a_short_flag_with_its_value_attached_is_refused(flag, text):
    with pytest.raises(ValueError, match=re.escape(text)):
        azure.validate(target(az=[["vm", "list", flag]]))


def test_other_short_flags_still_pass():
    azure.validate(target(az=[["vm", "list", "-g", "rg", "-d"]]))


def test_two_failures_then_a_good_run_wake_nobody():
    boom = RuntimeError("az exit 1: slow")
    out, watch = run_engine(answers([], boom, boom, [], []), target(), Clock(), 7)
    assert out == [[], [], [], [], [], [], []]
    assert "stopped" not in watch
