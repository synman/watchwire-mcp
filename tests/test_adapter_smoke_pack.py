"""smoke_pack adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import json, unittest
from watchwire_mcp.adapters import smoke_pack as a
from watchwire_mcp import engine


TARGET = {"pack": "example_pack"}

# Trimmed to the shape of a real answer (one passing target).
SAMPLE = {
    "status": "ok", "passed": 1, "failed": 0, "indeterminate": 0, "total": 1,
    "targets": [{"url": "https://shop.example.com/ answered", "passed": True}],
}


class Recorder:
    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return self.result


def result(status, *targets):
    """A get_pack_status result for (url, passed) pairs."""
    return {
        "status": status,
        "passed": sum(1 for _, p in targets if p is True),
        "failed": sum(1 for _, p in targets if p is False),
        "indeterminate": 0,
        "total": len(targets),
        "targets": [{"url": u, "passed": p} for u, p in targets],
    }


def snap(status, *targets):
    return a.snapshot(Recorder(result(status, *targets)), TARGET)


class SourceConstantsTests(unittest.TestCase):
    def test_source_mount_and_min_poll(self):
        self.assertEqual(a.SOURCE, "smoke_pack")
        self.assertEqual(a.MOUNT, "smoke-mcp")
        self.assertEqual(a.MIN_POLL, 300)
        self.assertGreaterEqual(a.MIN_POLL, 60)


class SnapshotTests(unittest.TestCase):
    def test_calls_get_pack_status_with_the_pack_name(self):
        rec = Recorder(SAMPLE)
        a.snapshot(rec, TARGET)
        self.assertEqual(rec.calls, [("get_pack_status", {"name": "example_pack"})])

    def test_sample_snapshot_is_exact_and_json_serializable(self):
        snapshot = a.snapshot(Recorder(SAMPLE), TARGET)
        self.assertEqual(snapshot, {"ref": "example_pack", "status": "ok", "failed": 0,
                                    "total": 1, "failing": [], "closed": False})
        self.assertEqual(json.loads(json.dumps(snapshot)), snapshot)

    def test_failing_urls_are_sorted_and_capped_at_ten(self):
        targets = [("u%02d" % i, False) for i in reversed(range(12))] + [("ok", True)]
        snapshot = a.snapshot(Recorder(result("fail", *targets)), TARGET)
        self.assertEqual(snapshot["failing"], ["u%02d" % i for i in range(10)])
        self.assertEqual(snapshot["failed"], 12)

    def test_record_not_found_raises_value_error(self):
        with self.assertRaisesRegex(ValueError, "smoke_pack: record not found: example_pack"):
            a.snapshot(Recorder({"error": "unknown pack"}), TARGET)
        with self.assertRaisesRegex(ValueError, "smoke_pack: record not found: example_pack"):
            a.snapshot(Recorder("no such pack"), TARGET)


class DiffTests(unittest.TestCase):
    def test_same_snapshot_gives_nothing(self):
        s = snap("ok", ("a", True))
        self.assertEqual(a.diff(s, s), [])

    def test_status_change_gives_the_status_line(self):
        old = snap("ok", ("a", True))
        new = snap("degraded", ("a", False), ("b", True))
        self.assertEqual(a.diff(old, new),
                         ["pack example_pack ok → degraded, 1/2 failed"])

    def test_same_status_with_a_changed_failing_set_gives_the_failing_line(self):
        old = snap("fail", ("a", False), ("b", True))
        new = snap("fail", ("a", False), ("c", False))
        self.assertEqual(a.diff(old, new), ["pack example_pack failing now: a, c"])

    def test_same_status_and_same_failing_set_gives_nothing(self):
        old = snap("fail", ("a", False))
        new = snap("fail", ("a", False), ("b", True))
        self.assertEqual(a.diff(old, new), [])

    def test_operator_change_is_not_filtered_out(self):
        old = dict(snap("ok", ("a", True)), by="alex.example")
        new = dict(snap("fail", ("a", False)), by="Alex Example")
        self.assertEqual(a.diff(old, new), ["pack example_pack ok → fail, 1/1 failed"])


class EngineTests(unittest.TestCase):
    def test_engine_reports_a_changed_pack_as_a_new_line(self):
        old_snap = a.snapshot(Recorder(result("ok", ("a", True))), TARGET)
        watches = {"w1": {"source": "smoke_pack", "target": TARGET, "owner": None, "expires": None,
                          "cursor": old_snap, "closed": False, "stopped": None}}
        new_response = result("fail", ("a", False))
        lines, cursors = engine.poll_watches(watches, lambda adapter: Recorder(new_response), 1000, {})
        self.assertEqual(lines, ["NEW w1 src=smoke_pack :: pack example_pack ok → fail, 1/1 failed"])
        self.assertEqual(len(cursors), 1)


if __name__ == "__main__":
    unittest.main()
