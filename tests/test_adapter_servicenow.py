"""servicenow adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import json, unittest
from watchwire_mcp.adapters import servicenow as a
from watchwire_mcp import engine


TARGET = {"table": "problem", "sys_id": "00000000000000000000000000000001", "number": "PRB0000100"}
LIVE_ROW = {"number": "PRB0000100", "sys_updated_by": "user001", "active": "true", "state": "New",
            "sys_updated_on": "2026-12-04 12:45:42", "priority": "3 - Moderate", "assigned_to": ""}
LIVE_SNAP = {"number": "PRB0000100", "state": "New", "priority": "3 - Moderate", "assigned_to": "",
             "updated": "2026-12-04 12:45:42", "by": "user001", "closed": False}


def reader(row):
    """A fake call that answers table_query with one row, and records what it was asked."""
    seen = []

    def call(tool, args):
        seen.append((tool, args))
        return {"result": [row]} if row is not None else {"result": []}
    call.seen = seen
    return call


def snap(**changes):
    s = dict(LIVE_SNAP)
    s.update(changes)
    return s


class ServiceNowAdapterTests(unittest.TestCase):
    def test_module_constants(self):
        self.assertEqual(a.SOURCE, "servicenow")
        self.assertEqual(a.MOUNT, "snow-mcp")
        self.assertEqual(a.MIN_POLL, 60)
        self.assertGreaterEqual(a.MIN_POLL, 60)

    def test_snapshot_asks_table_query_for_the_one_row(self):
        call = reader(LIVE_ROW)
        a.snapshot(call, TARGET)
        self.assertEqual(call.seen, [("table_query", {
            "table": "problem",
            "query": "sys_id=00000000000000000000000000000001",
            "fields": "number,state,active,priority,assigned_to,sys_updated_on,sys_updated_by",
            "limit": 1})])

    def test_snapshot_of_live_sample_is_expected_and_json_safe(self):
        s = a.snapshot(reader(LIVE_ROW), TARGET)
        self.assertEqual(s, LIVE_SNAP)
        self.assertEqual(json.loads(json.dumps(s)), s)

    def test_snapshot_uses_display_value_of_dict_fields(self):
        row = dict(LIVE_ROW, state={"value": "1", "display_value": "In Progress"},
                   assigned_to={"value": "u1", "display_value": "Alex Example"})
        s = a.snapshot(reader(row), TARGET)
        self.assertEqual(s["state"], "In Progress")
        self.assertEqual(s["assigned_to"], "Alex Example")

    def test_closed_when_active_is_false(self):
        s = a.snapshot(reader(dict(LIVE_ROW, active="false")), TARGET)
        self.assertIs(s["closed"], True)

    def test_record_not_found_raises_value_error(self):
        with self.assertRaises(ValueError) as cm:
            a.snapshot(reader(None), TARGET)
        self.assertIn("servicenow: record not found:", str(cm.exception))

    def test_diff_of_snapshot_with_itself_is_empty(self):
        self.assertEqual(a.diff(LIVE_SNAP, LIVE_SNAP), [])

    def test_bare_update_gives_no_line(self):
        new = snap(updated="2026-12-04 13:00:00", by="user001")
        self.assertEqual(a.diff(LIVE_SNAP, new), [])

    def test_state_change_gives_arrow_line(self):
        self.assertEqual(a.diff(LIVE_SNAP, snap(state="In Progress")),
                         ["PRB0000100 state: New → In Progress"])

    def test_priority_change_gives_arrow_line(self):
        self.assertEqual(a.diff(LIVE_SNAP, snap(priority="2 - High")),
                         ["PRB0000100 priority: 3 - Moderate → 2 - High"])

    def test_assigned_to_change_gives_arrow_line(self):
        self.assertEqual(a.diff(LIVE_SNAP, snap(assigned_to="Alex Example")),
                         ["PRB0000100 assigned_to:  → Alex Example"])

    def test_operator_change_is_not_filtered_by_author(self):
        new = snap(state="Closed", updated="2026-12-04 14:00:00", by="Alex Example")
        self.assertEqual(a.diff(LIVE_SNAP, new), ["PRB0000100 state: New → Closed"])

    def test_engine_end_to_end_gives_new_line(self):
        call = reader(dict(LIVE_ROW, state="In Progress"))
        watches = {"w1": {"source": "servicenow", "target": TARGET, "owner": "me@h",
                          "expires": None, "cursor": LIVE_SNAP, "closed": False, "stopped": None}}
        lines, cursors = engine.poll_watches(watches, lambda adapter: call, 10_000, {})
        self.assertEqual(lines, ["NEW w1 src=servicenow :: PRB0000100 state: New → In Progress"])
        self.assertEqual(len(cursors), 1)


FIELDS_TARGET = {"table": "incident", "sys_id": "4f1c2e9a8b7d6c5e4f3a2b1c0d9e8f7a", "fields": ["state", "major_incident_state"]}
INC_ROW = dict(LIVE_ROW, number="INC0000200", major_incident_state="accepted")


class ServiceNowFieldsTests(unittest.TestCase):
    def test_snapshot_asks_for_the_watched_fields_too(self):
        call = reader(INC_ROW)
        s = a.snapshot(call, FIELDS_TARGET)
        self.assertEqual(call.seen[0][1]["fields"],
                         a.FIELDS + ",state,major_incident_state")
        self.assertEqual(s["watched"], {"state": "New", "major_incident_state": "accepted"})

    def test_snapshot_without_fields_has_no_watched_key(self):
        self.assertNotIn("watched", a.snapshot(reader(LIVE_ROW), TARGET))

    def test_update_and_assignee_change_alone_do_not_wake(self):
        old = a.snapshot(reader(INC_ROW), FIELDS_TARGET)
        row = dict(INC_ROW, sys_updated_on="2026-12-09 15:59:00", sys_updated_by="pager",
                   assigned_to="Someone Else", priority="1 - Critical")
        self.assertEqual(a.diff(old, a.snapshot(reader(row), FIELDS_TARGET)), [])

    def test_a_watched_field_change_gives_one_line_and_no_updated_line(self):
        old = a.snapshot(reader(INC_ROW), FIELDS_TARGET)
        row = dict(INC_ROW, sys_updated_on="2026-12-09 16:10:00", major_incident_state="rejected")
        self.assertEqual(a.diff(old, a.snapshot(reader(row), FIELDS_TARGET)),
                         ["INC0000200 major_incident_state: accepted → rejected"])

    def test_engine_end_to_end_skips_noise_and_keeps_the_cursor(self):
        old = a.snapshot(reader(INC_ROW), FIELDS_TARGET)
        noisy = reader(dict(INC_ROW, sys_updated_on="2026-12-09 15:59:00", assigned_to="X"))
        watches = {"w1": {"source": "servicenow", "target": FIELDS_TARGET, "owner": "me@h",
                          "expires": None, "cursor": old, "closed": False, "stopped": None}}
        lines, cursors = engine.poll_watches(watches, lambda adapter: noisy, 10_000, {})
        self.assertEqual((lines, cursors), ([], []))

    def test_check_target_accepts_good_fields_and_no_fields(self):
        a.check_target(FIELDS_TARGET)
        a.check_target(TARGET)

    def test_check_target_refuses_bad_fields(self):
        for bad in ([], "state", ["state", "state"], ["State"], ["state,priority"],
                    ["sys_id^ORactive=true"], [1], ["f%d" % i for i in range(11)]):
            with self.subTest(fields=bad), self.assertRaises(ValueError):
                a.check_target({"table": "incident", "sys_id": "4f1c2e9a8b7d6c5e4f3a2b1c0d9e8f7a", "fields": bad})


if __name__ == "__main__":
    unittest.main()


class ServiceNowTargetTests(unittest.TestCase):
    def test_check_target_refuses_a_query_or_odd_sys_id(self):
        for bad in ("abc", "x^ORactive=true", "4F1C2E9A8B7D6C5E4F3A2B1C0D9E8F7A",
                    "4f1c2e9a8b7d6c5e4f3a2b1c0d9e8f7a^ORactive=true", 7, ""):
            with self.subTest(sys_id=bad), self.assertRaisesRegex(ValueError, "sys_id"):
                a.check_target({"table": "incident", "sys_id": bad})

    def test_check_target_refuses_a_table_that_is_not_a_name(self):
        for bad in ("Incident", "incident^ORactive", "sys user", "", 3):
            with self.subTest(table=bad), self.assertRaisesRegex(ValueError, "table"):
                a.check_target({"table": bad, "sys_id": "4f1c2e9a8b7d6c5e4f3a2b1c0d9e8f7a"})
