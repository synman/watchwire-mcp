"""snow_approvals adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import json, unittest
from watchwire_mcp.adapters import snow_approvals as a
from watchwire_mcp import engine


def row(sys_id, state, doc, approver="Alex Example", sysapproval=None):
    r = {"sys_id": sys_id, "state": state, "approver": {"display_value": approver},
         "document_id": {"display_value": doc}}
    if sysapproval is not None:
        r["sysapproval"] = {"display_value": sysapproval}
    return r


ROWS = [
    row("aaa1", "Requested", "Problem: PRB0000001", sysapproval="PRB0000001"),
    row("bbb2", "Requested", "Requested Item: RITM0000002"),
    row("ccc3", "Approved", "Change Request: CHG0000003"),
]


class RecordingCall:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return self.reply


class SequenceCall:
    """Serves one reply per read, in order."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return self.replies.pop(0)


class SnowApprovalsAdapterTests(unittest.TestCase):
    def test_contract_values(self):
        self.assertEqual(a.SOURCE, "snow_approvals")
        self.assertEqual(a.MOUNT, "snow-mcp")
        self.assertEqual(a.MIN_POLL, 60)
        self.assertGreaterEqual(a.MIN_POLL, 60)

    def test_snapshot_calls_my_approvals_with_limit_and_no_type(self):
        call = RecordingCall({"result": []})
        a.snapshot(call, {})
        self.assertEqual(call.calls, [("snow_my_approvals", {"limit": 50})] * 2)

    def test_snapshot_passes_type_through(self):
        call = RecordingCall({"result": []})
        a.snapshot(call, {"type": "change_request"})
        self.assertEqual(call.calls, [("snow_my_approvals", {"limit": 50, "type": "change_request"})] * 2)

    def test_second_read_keeps_a_row_the_first_read_omitted(self):
        call = SequenceCall([{"result": [ROWS[0]]}, {"result": ROWS[:2]}])
        snap = a.snapshot(call, {})
        self.assertEqual(snap["pending"], {"aaa1": "Problem: PRB0000001",
                                           "bbb2": "Requested Item: RITM0000002"})
        self.assertEqual(len(call.calls), 2)

    def test_delegated_requested_row_is_never_pending(self):
        delegated = dict(row("ggg7", "Requested", "Change Request: CHG0000007"), via="delegate")
        snap = a.snapshot(RecordingCall({"result": [delegated]}), {})
        self.assertNotIn("ggg7", snap["pending"])

    def test_row_without_via_is_pending(self):
        snap = a.snapshot(RecordingCall({"result": [row("hhh8", "Requested", "Problem: PRB0000008")]}), {})
        self.assertIn("hhh8", snap["pending"])

    def test_row_the_first_read_had_and_the_second_omits_is_still_pending(self):
        call = SequenceCall([{"result": ROWS[:2]}, {"result": [ROWS[0]]}])
        snap = a.snapshot(call, {})
        self.assertEqual(snap["pending"], {"aaa1": "Problem: PRB0000001",
                                           "bbb2": "Requested Item: RITM0000002"})
        self.assertEqual(len(call.calls), 2)

    def test_row_with_null_via_is_pending(self):
        nulled = dict(row("iii9", "Requested", "Problem: PRB0000009"), via=None)
        snap = a.snapshot(RecordingCall({"result": [nulled]}), {})
        self.assertIn("iii9", snap["pending"])

    def test_row_absent_from_both_reads_is_gone(self):
        old = {"pending": {"aaa1": "Problem: PRB0000001", "bbb2": "Requested Item: RITM0000002"},
               "closed": False}
        call = SequenceCall([{"result": [ROWS[0]]}, {"result": [ROWS[0]]}])
        new = a.snapshot(call, {})
        self.assertNotIn("bbb2", new["pending"])
        self.assertEqual(a.diff(old, new), ["approval no longer waiting: Requested Item: RITM0000002"])

    def test_snapshot_keeps_only_requested_rows_and_is_never_closed(self):
        snap = a.snapshot(RecordingCall({"result": ROWS}), {})
        self.assertEqual(snap, {"pending": {"aaa1": "Problem: PRB0000001",
                                            "bbb2": "Requested Item: RITM0000002"},
                                "closed": False})
        self.assertEqual(json.loads(json.dumps(snap)), snap)

    def test_document_falls_back_to_sysapproval_then_sys_id(self):
        rows = [{"sys_id": "ddd4", "state": "Requested", "sysapproval": {"display_value": "TASK0000004"}},
                {"sys_id": "eee5", "state": "Requested"}]
        snap = a.snapshot(RecordingCall({"result": rows}), {})
        self.assertEqual(snap["pending"], {"ddd4": "TASK0000004", "eee5": "eee5"})

    def test_operator_approver_is_not_filtered_out(self):
        rows = [row("fff6", "Requested", "Problem: PRB0000006", approver="Alex Example")]
        snap = a.snapshot(RecordingCall({"result": rows}), {})
        self.assertIn("fff6", snap["pending"])

    def test_diff_of_snapshot_with_itself_is_empty(self):
        snap = a.snapshot(RecordingCall({"result": ROWS}), {})
        self.assertEqual(a.diff(snap, snap), [])

    def test_diff_new_sys_id_gives_approval_waiting_line(self):
        old = {"pending": {"aaa1": "Problem: PRB0000001"}, "closed": False}
        new = {"pending": {"aaa1": "Problem: PRB0000001", "bbb2": "Requested Item: RITM0000002"},
               "closed": False}
        self.assertEqual(a.diff(old, new), ["approval waiting: Requested Item: RITM0000002"])

    def test_diff_gone_sys_id_gives_no_longer_waiting_line(self):
        old = {"pending": {"aaa1": "Problem: PRB0000001", "bbb2": "Requested Item: RITM0000002"},
               "closed": False}
        new = {"pending": {"aaa1": "Problem: PRB0000001"}, "closed": False}
        self.assertEqual(a.diff(old, new), ["approval no longer waiting: Requested Item: RITM0000002"])

    def test_approval_decided_by_operator_still_gives_its_line(self):
        old = {"pending": {"aaa1": "Problem: PRB0000001"}, "closed": False}
        decided = row("aaa1", "Approved", "Problem: PRB0000001")
        new = a.snapshot(RecordingCall({"result": [decided]}), {})
        self.assertEqual(a.diff(old, new), ["approval no longer waiting: Problem: PRB0000001"])

    def test_engine_end_to_end_gives_new_line(self):
        cursor = {"pending": {"aaa1": "Problem: PRB0000001"}, "closed": False}
        watches = {"w1": {"source": "snow_approvals", "target": {}, "owner": "me@h", "expires": None,
                          "cursor": cursor, "closed": False, "stopped": None}}
        call = RecordingCall({"result": ROWS})
        lines, cursors = engine.poll_watches(watches, lambda adapter: call, 1000, {})
        self.assertEqual(lines, ["NEW w1 src=snow_approvals :: approval waiting: Requested Item: RITM0000002"])
        self.assertEqual(len(cursors), 1)


if __name__ == "__main__":
    unittest.main()
