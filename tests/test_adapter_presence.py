"""presence adapter tests: a fake call returning the meeting_captions shape; time.sleep patched. No network."""
import unittest
from unittest import mock

from watchwire_mcp.adapters import presence as a


CHAT = "19:meeting_fake0001@thread.v2"
GUEST = "Helper Bot"
TARGET = {"chat_id": CHAT, "guest": GUEST}
JOIN = "https://teams.example.invalid/l/meetup-join/fake"


def answer(in_call=True):
    """A meeting_captions answer, with a fake join link that must never leak."""
    return {
        "chat_id": CHAT, "status": "running", "running": True, "topic": "Fake Meeting",
        "cursor": 1000000000, "utterances": [], "count": 0,
        "roster": [{"name": GUEST, "where": "call", "account": "guest", "mic": "muted"}],
        "call_type": "meeting", "chat": "watching", "join_url": JOIN,
        "guest": {"guestName": GUEST, "status": "running", "running": True,
                  "in_call": in_call, "hand_raised": None},
    }


def reads(*values):
    """A fake call that returns one answer per read, in order."""
    return mock.Mock(side_effect=[answer(v) for v in values])


class PresenceSnapshotTests(unittest.TestCase):
    def snap(self, call):
        with mock.patch("watchwire_mcp.adapters.presence.time.sleep") as sleep:
            result = a.snapshot(call, TARGET)
        return result, sleep

    def test_in_call_on_first_read_never_sleeps(self):
        call = reads(True)
        result, sleep = self.snap(call)
        self.assertEqual(call.call_count, 1)
        sleep.assert_not_called()
        self.assertTrue(result["in_call"])

    def test_false_then_true_confirms_back_in_call(self):
        call = reads(False, True)
        result, sleep = self.snap(call)
        self.assertEqual(call.call_count, 2)
        sleep.assert_called_once_with(30)
        self.assertTrue(result["in_call"])

    def test_false_then_false_reports_out_of_call(self):
        call = reads(False, False)
        result, sleep = self.snap(call)
        self.assertEqual(call.call_count, 2)
        sleep.assert_called_once_with(30)
        self.assertFalse(result["in_call"])

    def test_sends_exact_tool_and_arguments(self):
        call = reads(True)
        self.snap(call)
        call.assert_called_once_with("meeting_captions", {
            "chatId": CHAT, "guestName": GUEST, "sinceSeq": 1000000000, "limit": 1})

    def test_snapshot_holds_only_the_presence_fields(self):
        result, _ = self.snap(reads(True))
        self.assertEqual(result, {"ref": CHAT, "guest": GUEST, "in_call": True, "closed": False})
        self.assertNotIn(JOIN, str(result))
        self.assertNotIn("join", str(result).lower())

    def test_missing_guest_dict_raises_not_found_without_sleep(self):
        call = mock.Mock(return_value={"chat_id": CHAT, "status": "running"})
        with self.assertRaises(ValueError) as ctx, mock.patch(
                "watchwire_mcp.adapters.presence.time.sleep") as sleep:
            a.snapshot(call, TARGET)
        self.assertEqual(str(ctx.exception), "presence: record not found: %s" % CHAT)
        sleep.assert_not_called()

    def test_non_dict_answer_raises_not_found_without_sleep(self):
        call = mock.Mock(return_value=["not", "a", "dict"])
        with self.assertRaises(ValueError) as ctx, mock.patch(
                "watchwire_mcp.adapters.presence.time.sleep") as sleep:
            a.snapshot(call, TARGET)
        self.assertEqual(str(ctx.exception), "presence: record not found: %s" % CHAT)
        sleep.assert_not_called()

    def test_non_bool_in_call_raises_unreadable_without_sleep(self):
        call = reads(None)
        with self.assertRaises(ValueError) as ctx, mock.patch(
                "watchwire_mcp.adapters.presence.time.sleep") as sleep:
            a.snapshot(call, TARGET)
        self.assertEqual(str(ctx.exception), "presence: guest status unreadable: %s" % GUEST)
        sleep.assert_not_called()


class PresenceDiffTests(unittest.TestCase):
    def state(self, in_call):
        return {"ref": CHAT, "guest": GUEST, "in_call": in_call, "closed": False}

    def test_true_to_true_is_silent(self):
        self.assertEqual(a.diff(self.state(True), self.state(True)), [])

    def test_true_to_false_reports_guest_out(self):
        self.assertEqual(a.diff(self.state(True), self.state(False)),
                         ["Guest out: %s not in %s, rejoin on the channel key" % (GUEST, CHAT)])

    def test_false_to_true_reports_guest_back_in(self):
        self.assertEqual(a.diff(self.state(False), self.state(True)),
                         ["Guest back in: %s in %s" % (GUEST, CHAT)])

    def test_false_to_false_is_silent(self):
        self.assertEqual(a.diff(self.state(False), self.state(False)), [])


class PresenceTableRowsTests(unittest.TestCase):
    """Each row of the state table, end to end: first read, second read, snapshot, diff events."""

    def run_row(self, old_in_call, *reads_seq):
        call = reads(*reads_seq)
        with mock.patch("watchwire_mcp.adapters.presence.time.sleep") as sleep:
            new = a.snapshot(call, TARGET)
        old = {"ref": CHAT, "guest": GUEST, "in_call": old_in_call, "closed": False}
        return new, a.diff(old, new), sleep

    def test_row_true_true_no_sleep_no_event(self):
        new, events, sleep = self.run_row(True, True)
        self.assertTrue(new["in_call"])
        self.assertEqual(events, [])
        sleep.assert_not_called()

    def test_row_true_false_true_no_event(self):
        new, events, sleep = self.run_row(True, False, True)
        self.assertTrue(new["in_call"])
        self.assertEqual(events, [])
        sleep.assert_called_once_with(30)

    def test_row_true_false_false_one_guest_out_line(self):
        new, events, sleep = self.run_row(True, False, False)
        self.assertFalse(new["in_call"])
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].startswith("Guest out: "))
        sleep.assert_called_once_with(30)

    def test_row_false_true_no_sleep_one_back_in_line(self):
        new, events, sleep = self.run_row(False, True)
        self.assertTrue(new["in_call"])
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].startswith("Guest back in: "))
        sleep.assert_not_called()

    def test_row_false_false_false_no_event(self):
        new, events, sleep = self.run_row(False, False, False)
        self.assertFalse(new["in_call"])
        self.assertEqual(events, [])
        sleep.assert_called_once_with(30)


class PresenceContractTests(unittest.TestCase):
    def test_module_constants_are_the_contract(self):
        self.assertEqual(a.SOURCE, "presence")
        self.assertEqual(a.MOUNT, "az-meetings-mcp")
        self.assertEqual(a.MIN_POLL, 300)
        self.assertEqual(a.CONFIRM_SECONDS, 30)


if __name__ == "__main__":
    unittest.main()
