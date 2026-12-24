"""The json_value check: one value picked from a JSON file, from validation to the wake line."""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pusher"))
import watch_push
from watchwire_mcp import checks as c
from watchwire_mcp import select as leaf
from watchwire_mcp.adapters import mcp
from watchwire_mcp.adapters import process

PATH = "~/state/app.json"
CHECK = {"name": "v", "kind": "json_value", "path": PATH, "select": "usage.pct", "op": "above", "value": 80}
DOC = {"usage": {"pct": 90, "label": "x", "ok": True, "none": None, "list": [1], "obj": {"a": 1}}}
OPS = {"above": 1, "below": 1, "equals": 1, "differs": 1, "present": None, "absent": None}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def write(home, text, name="app.json"):
    folder = home / "state"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)


def with_fields(**fields):
    return dict(CHECK, **fields)


# Validation: every row of the table, first matching row wins.

@pytest.mark.parametrize("change,text", [
    ({"path": "~/a/../b.json"}, "path must start with ~/ and have no .. segment"),
    ({"path": "/tmp/app.json"}, "path must start with ~/ and have no .. segment"),
    ({"path": "~/.ssh/app.json"}, "path reads a protected location"),
    ({"path": "~/credentials/app.json"}, "path reads a protected location"),
    ({"path": "~/.claude/kb-store/knowledge/topic.md"}, "path reads a protected location"),
    ({"path": "~/state/*.json"}, "path may not hold a wildcard"),
    ({"path": "~/state/[ab].json"}, "path may not hold a wildcard"),
    ({"select": 5}, "select must be a non-empty string"),
    ({"select": ""}, "select must be a non-empty string"),
    ({"select": "a" * 121}, "check v select must be 1 to 120 characters"),
    ({"select": "rows[x]"}, "check v select must be keys and"),
    ({"select": "rows[*].x"}, "select may not use \\[\\*\\]"),
    ({"op": "sometimes"}, "op must be above, below, equals, differs, present or absent"),
    ({"value": "80"}, "value must be a number"),
    ({"value": True}, "value must be a number"),
    ({"value": float("nan")}, "value must be a number"),
    ({"value": float("inf")}, "value must be a number"),
    ({"op": "below", "value": "80"}, "value must be a number"),
    ({"op": "below", "value": True}, "value must be a number"),
    ({"op": "below", "value": float("nan")}, "value must be a number"),
    ({"op": "equals", "value": float("nan")}, "value must be a string, number or bool"),
    ({"op": "equals", "value": float("inf")}, "value must be a string, number or bool"),
    ({"op": "differs", "value": float("-inf")}, "value must be a string, number or bool"),
    ({"op": "equals", "value": [1]}, "value must be a string, number or bool"),
    ({"op": "equals", "value": ""}, "value must be a string, number or bool"),
    ({"op": "differs", "value": "x" * 201}, "value must be a string, number or bool"),
    ({"op": "present", "value": 1}, "takes no value with op present"),
    ({"op": "absent", "value": "x"}, "takes no value with op absent"),
])
def test_bad_json_value_fields_are_refused(change, text):
    with pytest.raises(ValueError, match=text):
        c.validate_check(with_fields(**change))


@pytest.mark.parametrize("spec", [
    CHECK,
    dict(CHECK, op="below", value=-3),
    dict(CHECK, op="equals", value="ok"),
    dict(CHECK, op="equals", value=True),
    dict(CHECK, op="differs", value=1.5),
    dict(CHECK, op="differs", value="x" * 200),
    {"name": "v", "kind": "json_value", "path": PATH, "select": "usage.pct", "op": "present"},
    {"name": "v", "kind": "json_value", "path": PATH, "select": "usage.pct", "op": "absent"},
])
def test_good_json_value_fields_are_accepted(spec):
    c.validate_check(spec)


def test_a_value_is_required_for_the_valued_ops():
    spec = {k: v for k, v in CHECK.items() if k != "value"}
    with pytest.raises(ValueError, match="value must be a number"):
        c.validate_check(spec)
    spec["op"] = "equals"
    with pytest.raises(ValueError, match="value must be a string, number or bool"):
        c.validate_check(spec)


def test_a_credentials_directory_is_refused_by_validation():
    with pytest.raises(ValueError, match="path reads a protected location"):
        c.validate_check({"name": "n", "kind": "changed", "path": "~/credentials/*.json"})


def test_the_menu_holds_json_value_with_its_optional_value():
    assert c.KINDS["json_value"] == ("path", "select", "op")
    assert c.OPTIONAL["json_value"] == ("value",)
    assert c.JSON_OPS == ("above", "below", "equals", "differs", "present", "absent")


# Runtime: every cell of the table at least once.

@pytest.mark.parametrize("select,op,value,expected", [
    ("usage.pct", "above", 80, True), ("usage.pct", "above", 95, False),
    ("usage.pct", "below", 100, True), ("usage.pct", "below", 50, False),
    ("usage.pct", "equals", 90, True), ("usage.pct", "equals", 91, False),
    ("usage.pct", "differs", 91, True), ("usage.pct", "differs", 90, False),
    ("usage.pct", "present", None, True), ("usage.pct", "absent", None, False),
    ("usage.label", "equals", "x", True), ("usage.label", "differs", "y", True),
    ("usage.label", "above", 5, False), ("usage.label", "below", 5, False),
    ("usage.label", "present", None, True), ("usage.label", "absent", None, False),
    ("usage.ok", "equals", True, True), ("usage.ok", "equals", 1, False),
    ("usage.ok", "differs", 1, True), ("usage.ok", "above", 0, False),
    ("usage.list", "present", None, True), ("usage.list", "equals", 1, False),
    ("usage.list", "differs", 1, False), ("usage.list", "above", 0, False),
    ("usage.list", "absent", None, False), ("usage.obj", "present", None, True),
    ("usage.none", "present", None, False), ("usage.none", "absent", None, True),
    ("usage.missing", "present", None, False), ("usage.missing", "absent", None, True),
    ("usage.missing", "above", 1, False), ("usage.missing", "equals", "x", False),
    ("usage.missing", "differs", "x", False),
])
def test_each_runtime_cell(home, select, op, value, expected):
    write(home, json.dumps(DOC))
    assert watch_push.json_value(PATH, select, op, value) is expected


@pytest.mark.parametrize("op", list(OPS))
def test_a_missing_file_is_false_for_every_op(home, op):
    assert watch_push.json_value(PATH, "usage.pct", op, OPS[op]) is False


@pytest.mark.parametrize("op", list(OPS))
def test_a_file_that_is_not_json_is_false_for_every_op(home, op):
    write(home, "usage: 90\n")
    assert watch_push.json_value(PATH, "usage.pct", op, OPS[op]) is False


@pytest.mark.parametrize("op", list(OPS))
def test_a_protected_path_is_never_read_for_any_op(home, op):
    folder = home / ".ssh"
    folder.mkdir()
    (folder / "app.json").write_text(json.dumps(DOC))
    assert watch_push.json_value("~/.ssh/app.json", "usage.pct", op, OPS[op]) is False


def test_a_symlink_into_ssh_is_never_read(home):
    secret = home / ".ssh" / "secret.json"
    secret.parent.mkdir()
    secret.write_text(json.dumps(DOC))
    folder = home / "state"
    folder.mkdir(parents=True)
    (folder / "app.json").symlink_to(secret)
    assert watch_push.json_value(PATH, "usage.pct", "above", 80) is False


def test_a_file_over_json_max_reads_false(home):
    write(home, '{"usage": {"pct": 90}, "pad": "' + "x" * watch_push.JSON_MAX + '"}')
    assert watch_push.json_value(PATH, "usage.pct", "above", 80) is False


def _sized(size):
    """A valid JSON document of exactly size bytes whose usage.pct is 90."""
    head, tail = '{"usage": {"pct": 90}, "pad": "', '"}'
    return head + "x" * (size - len(head) - len(tail)) + tail


def test_the_size_limit_is_exact(home):
    write(home, _sized(watch_push.JSON_MAX))
    assert watch_push.json_value(PATH, "usage.pct", "above", 80) is True
    write(home, _sized(watch_push.JSON_MAX + 1))
    assert watch_push.json_value(PATH, "usage.pct", "above", 80) is False


@pytest.mark.parametrize("op", ["above", "below"])
def test_a_value_equal_to_the_limit_is_neither_above_nor_below(home, op):
    write(home, json.dumps(DOC))
    assert watch_push.json_value(PATH, "usage.pct", op, 90) is False


def test_a_pretty_printed_multi_line_file_is_read_whole(home):
    write(home, json.dumps(DOC, indent=2))
    assert watch_push.json_value(PATH, "usage.pct", "above", 80) is True


def test_a_nested_select_with_a_list_index(home):
    write(home, json.dumps({"accounts": [{"usage": {"pct": 10}}, {"usage": {"pct": 95}}]}))
    assert watch_push.json_value(PATH, "accounts[1].usage.pct", "above", 80) is True
    assert watch_push.json_value(PATH, "accounts[0].usage.pct", "above", 80) is False


# The wake line: snapshot, advance and diff for a false then true report.

def report(value):
    return lambda tool, args: {"age": 1, "report": {"v": value}}


def test_the_valued_wake_line_through_snapshot_advance_and_diff():
    target = {"node": "n", "checks": [CHECK]}
    first = process.snapshot(report(False), target)
    second = process.snapshot(report(True), target)
    assert process.diff(first, second) == ["Check v: usage.pct above 80 on n"]
    cursor = process.advance(first, second)
    assert process.diff(cursor, process.snapshot(report(True), target)) == []
    assert process.diff(cursor, process.snapshot(report(False), target)) == []


@pytest.mark.parametrize("op", ["present", "absent"])
def test_the_wake_line_of_an_op_with_no_value_names_the_select_and_op(op):
    target = {"node": "n", "checks": [{"name": "v", "kind": "json_value", "path": PATH,
                                       "select": "usage.pct", "op": op}]}
    first = process.snapshot(report(False), target)
    second = process.snapshot(report(True), target)
    assert process.diff(first, second) == ["Check v: usage.pct %s on n" % op]


def test_a_string_limit_is_cut_to_64_characters():
    target = {"node": "n", "checks": [with_fields(select="usage.label", op="equals", value="z" * 100)]}
    text = process.snapshot(report(False), target)["limits"]["v"]
    assert text == "usage.label equals " + "z" * 64


# Not debounced: a true then false file reports false on the first cycle that sees it.

def test_json_value_is_reported_as_read_with_no_debounce(home):
    class Client:
        def __init__(self, url):
            pass

        def call(self, tool, args):
            return {"checks": [CHECK]}
    write(home, json.dumps({"usage": {"pct": 90}}))
    state = watch_push.new_state([CHECK])
    config = {"node": "n", "url": "https://h.example/x", "bad_checks": 2, "probes": {}, "check_cache": None}
    assert watch_push.run_cycle(config, state, client_factory=Client) == {"v": True}
    write(home, json.dumps({"usage": {"pct": 10}}))
    assert watch_push.run_cycle(config, state, client_factory=Client) == {"v": False}


# The select leaf: default messages unchanged, and mcp re-exports the leaf's functions.

def test_the_mcp_select_default_text_is_unchanged():
    with pytest.raises(ValueError, match=r"^mcp select must be 1 to 120 characters$"):
        leaf.parse_select("a" * 121)
    with pytest.raises(ValueError, match=r"^mcp select must be keys and \[\*\] or \[n\], joined by dots: rows\[x\]$"):
        mcp.parse_select("rows[x]")


def test_mcp_parse_select_and_pick_are_the_leaf_functions():
    assert mcp.parse_select is leaf.parse_select
    assert mcp.pick is leaf.pick
    assert mcp.MAX_VALUES == leaf.MAX_VALUES


def test_pick_stops_just_past_max_values():
    assert leaf.MAX_VALUES == 1000
    steps = leaf.parse_select("rows[*]")
    assert len(leaf.pick({"rows": list(range(1000))}, steps)) == 1000
    with pytest.raises(RuntimeError, match=r"^mcp select found over 1000 values; narrow it$"):
        leaf.pick({"rows": list(range(1001))}, steps)
