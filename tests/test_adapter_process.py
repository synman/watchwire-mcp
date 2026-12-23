"""process adapter tests: a fake call returning the stored-report shape. No sleeps, no network."""
import pytest

from watchwire_mcp.adapters import process as a


NODE = "node-a"
CHECKS = [
    {"name": "nginx", "kind": "process", "match": "nginx"},
    {"name": "java", "kind": "process", "match": "java"},
]
TARGET = {"node": NODE, "checks": CHECKS, "stale_after": 300}


def fresh(report, age=10):
    return {"report": report, "received": 1000, "age": age}


def reader(answer):
    return lambda tool, args: answer


def snap(answer, target=TARGET):
    return a.snapshot(reader(answer), target)


PROCESS_KINDS = {"nginx": "process", "java": "process"}
MIXED_KINDS = {"L": "log_match", "C": "changed", "P": "process"}


def state(stale, down=(), up=(), limit=300, kinds=PROCESS_KINDS):
    return {"ref": NODE, "limit": limit, "stale": stale, "down": list(down), "up": list(up),
            "closed": False, "kinds": dict(kinds)}


def named(*names):
    return [{"name": n, "kind": "process", "match": n} for n in names]


# State model, one test per row.

def test_no_report_yet_is_stale_with_nothing_down_or_up():
    assert snap(None) == state(True)


def test_age_over_stale_after_is_stale_with_nothing_down_or_up():
    assert snap(fresh({"nginx": False}, age=301)) == state(True)


def test_age_exactly_stale_after_is_still_fresh():
    assert snap(fresh({"nginx": True, "java": True}, age=300)) == state(
        False, up=["java", "nginx"])


def test_fresh_with_a_false_name_is_down_and_not_up():
    assert snap(fresh({"nginx": True, "java": False})) == state(
        False, down=["java"], up=["nginx"])


def test_fresh_with_a_true_name_is_up_and_not_down():
    result = snap(fresh({"nginx": True, "java": True}))
    assert result["up"] == ["java", "nginx"]
    assert result["down"] == []


def test_fresh_with_an_absent_name_is_pending_neither_down_nor_up():
    target = {"node": NODE, "checks": named("zeta", "alpha", "mid")}
    assert snap(fresh({"mid": True}), target) == {
        "ref": NODE, "limit": 300, "stale": False, "down": [], "up": ["mid"], "closed": False,
        "kinds": {"zeta": "process", "alpha": "process", "mid": "process"}}


def test_absent_name_is_never_reported_down():
    target = {"node": NODE, "checks": named("ghost")}
    assert snap(fresh({}), target) == {
        "ref": NODE, "limit": 300, "stale": False, "down": [], "up": [], "closed": False,
        "kinds": {"ghost": "process"}}


def test_snapshot_carries_every_check_kind_stale_or_fresh():
    target = {"node": NODE, "checks": [
        {"name": "L", "kind": "log_match", "path": "~/l", "regex": "x"},
        {"name": "C", "kind": "changed", "path": "~/c"}]}
    assert snap(None, target)["kinds"] == {"L": "log_match", "C": "changed"}
    assert snap(fresh({"L": True}), target)["kinds"] == {"L": "log_match", "C": "changed"}


def test_names_outside_the_checks_are_ignored():
    assert snap(fresh({"nginx": True, "java": True, "extra": False})) == state(
        False, up=["java", "nginx"])


def test_default_stale_after_is_300():
    target = {"node": NODE, "checks": named("nginx")}
    assert snap(fresh({"nginx": True}, age=300), target)["limit"] == 300
    assert snap(fresh({"nginx": True}, age=301), target)["stale"] is True


def test_empty_or_bad_checks_are_refused():
    for bad in ([], [{"kind": "process", "match": "x"}], [{"name": "", "kind": "process"}],
                ["nginx"], "nginx", None):
        with pytest.raises(ValueError, match="process: bad target: checks"):
            snap(fresh({}), {"node": NODE, "checks": bad})


def test_old_processes_target_is_refused():
    with pytest.raises(KeyError):
        snap(fresh({}), {"node": NODE, "processes": ["nginx"]})


def test_default_call_is_a_placeholder():
    with pytest.raises(RuntimeError, match="process: no report reader installed"):
        a.default_call("report", {"node": NODE})


def test_module_constants_are_unchanged():
    assert a.MOUNT is None
    assert a.MIN_POLL == 60
    assert a.DEFAULT_STALE_AFTER == 300


# diff rules, in order.

def test_diff_fresh_to_stale_gives_the_stale_line():
    assert a.diff(state(False, up=["nginx"]), state(True)) == [
        "Node node-a report stale: no report within 300 s, pusher or node is down"]


def test_diff_stale_line_keeps_a_fractional_stale_after():
    new = dict(state(True), limit=120.5)
    assert a.diff(state(False), new) == [
        "Node node-a report stale: no report within 120.5 s, pusher or node is down"]


def test_diff_stale_to_stale_gives_nothing():
    assert a.diff(state(True), state(True)) == []


def test_diff_stale_to_stale_ignores_down_names():
    assert a.diff(state(True, ["nginx"]), state(True)) == []
    assert a.diff(state(True), state(True, ["nginx"])) == []


def test_diff_stale_to_fresh_gives_reporting_again():
    assert a.diff(state(True), state(False, up=["java"])) == [
        "Node node-a reporting again"]


def test_diff_stale_to_fresh_with_down_names_adds_down_lines():
    assert a.diff(state(True), state(False, ["java", "nginx"])) == [
        "Node node-a reporting again",
        "Process java down on node-a",
        "Process nginx down on node-a",
    ]


def test_diff_fresh_new_down_names_only():
    assert a.diff(state(False, ["java"]), state(False, ["java", "nginx"])) == [
        "Process nginx down on node-a"]


def test_diff_fresh_recovered_names_are_up_again():
    assert a.diff(state(False, ["java", "nginx"]), state(False, [], ["nginx"])) == [
        "Process nginx up again on node-a"]


def test_diff_fresh_recovered_to_pending_gives_no_up_again_line():
    assert a.diff(state(False, ["java"]), state(False)) == []


def test_diff_fresh_unchanged_gives_nothing():
    assert a.diff(state(False, ["java"]), state(False, ["java"])) == []


def test_diff_fresh_down_and_up_in_one_step_down_first():
    assert a.diff(state(False, ["java"]), state(False, ["nginx"], ["java"])) == [
        "Process nginx down on node-a",
        "Process java up again on node-a",
    ]


def test_diff_down_to_pending_gives_no_line():
    assert a.diff(state(False, ["java"]), state(False)) == []


def test_diff_pending_to_down_gives_a_down_line():
    assert a.diff(state(False), state(False, ["java"])) == [
        "Process java down on node-a"]


def test_diff_names_sorted_within_each_group():
    assert a.diff(state(False), state(False, ["zeta", "alpha"])) == [
        "Process alpha down on node-a",
        "Process zeta down on node-a",
    ]


# log_match and changed: one edge each, through diff.

def test_log_match_false_to_true_gives_matched():
    assert a.diff(state(False, down=["L"], kinds=MIXED_KINDS), state(False, up=["L"], kinds=MIXED_KINDS)) == [
        "Check L matched on node-a"]


def test_log_match_true_to_false_gives_no_line():
    assert a.diff(state(False, up=["L"], kinds=MIXED_KINDS), state(False, down=["L"], kinds=MIXED_KINDS)) == []


def test_log_match_from_pending_to_true_gives_no_line():
    assert a.diff(state(False, kinds=MIXED_KINDS), state(False, up=["L"], kinds=MIXED_KINDS)) == []


def test_changed_true_to_false_gives_changed():
    assert a.diff(state(False, up=["C"], kinds=MIXED_KINDS), state(False, down=["C"], kinds=MIXED_KINDS)) == [
        "Check C changed on node-a"]


def test_changed_false_to_true_gives_no_line():
    assert a.diff(state(False, down=["C"], kinds=MIXED_KINDS), state(False, up=["C"], kinds=MIXED_KINDS)) == []


def test_changed_from_pending_to_false_gives_no_line():
    assert a.diff(state(False, kinds=MIXED_KINDS), state(False, down=["C"], kinds=MIXED_KINDS)) == []


def test_changed_from_stale_gives_no_changed_line():
    assert a.diff(state(True, kinds=MIXED_KINDS), state(False, down=["C"], kinds=MIXED_KINDS)) == [
        "Node node-a reporting again"]


def test_process_lines_come_first_then_matched_then_changed():
    old = state(False, down=["L"], up=["C", "P"], kinds=MIXED_KINDS)
    new = state(False, down=["C", "P"], up=["L"], kinds=MIXED_KINDS)
    assert a.diff(old, new) == [
        "Process P down on node-a",
        "Check L matched on node-a",
        "Check C changed on node-a",
    ]


def test_diff_of_an_old_cursor_without_kinds_treats_every_name_as_process():
    old = {"ref": NODE, "limit": 300, "stale": False, "down": ["L"], "up": [], "closed": False}
    new = dict(old, down=[], up=["L"])
    assert a.diff(old, new) == ["Process L up again on node-a"]


# advance: the cursor the engine saves.

def test_advance_takes_new_when_either_side_is_stale():
    assert a.advance(state(True, down=["L"]), state(False, kinds=MIXED_KINDS)) == state(False, kinds=MIXED_KINDS)
    assert a.advance(state(False, down=["L"]), state(True, kinds=MIXED_KINDS)) == state(True, kinds=MIXED_KINDS)


def test_advance_carries_a_pending_down_name_from_old():
    assert a.advance(state(False, down=["L"], kinds=MIXED_KINDS), state(False, kinds=MIXED_KINDS)) == state(
        False, down=["L"], kinds=MIXED_KINDS)


def test_advance_carries_a_pending_up_name_from_old():
    assert a.advance(state(False, up=["C"], kinds=MIXED_KINDS), state(False, kinds=MIXED_KINDS)) == state(
        False, up=["C"], kinds=MIXED_KINDS)


def test_advance_does_not_carry_a_name_that_reports_now():
    assert a.advance(state(False, down=["L"], kinds=MIXED_KINDS), state(False, up=["L"], kinds=MIXED_KINDS)) == state(
        False, up=["L"], kinds=MIXED_KINDS)
