"""crashlytics adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import json, os, unittest
from watchwire_mcp.adapters import crashlytics as a
from watchwire_mcp import engine


PROJECT, APP = "example-app", "1:100000000001:android:0000000000000001"
TARGET = {"project": PROJECT, "app": APP}
ID1, ID2, ID3 = ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa2",
                 "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa3")
T1, T2, T3 = ("android.os.BinderProxy.transactNative",
              "com.example.support.BaseProgressActivity.onStart",
              "Native method - android.os.MessageQueue.nativePollOnce")

SAMPLE = """name: projects/100000000001/apps/%(app)s/reports/topIssues
groups: |
  - metrics:
      - eventsCount: '10'
    issue:
      id: %(id1)s
      title: %(t1)s
      errorType: FATAL
      state: OPEN
  - metrics:
      - eventsCount: '5'
    issue:
      id: %(id2)s
      title: %(t2)s
      errorType: FATAL
      state: OPEN
  - metrics:
      - eventsCount: '1'
    issue:
      id: %(id3)s
      title: %(t3)s
      errorType: ANR
      state: OPEN
nextPageToken: |
  EgEzGgwI7pDM2AYQ0PjfnwM=
displayName: |
  Top Issues
""" % {"app": APP, "id1": ID1, "t1": T1, "id2": ID2, "t2": T2, "id3": ID3, "t3": T3}

NO_ISSUES = "name: projects/x/reports/topIssues\ndisplayName: |\n  Top Issues\n"


class Recorder:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return self.reply


def snap(issues, **extra):
    d = {"ref": APP, "issues": dict(issues), "closed": False}
    d.update(extra)
    return d


class CrashlyticsAdapterTests(unittest.TestCase):
    def test_module_constants(self):
        self.assertEqual(a.SOURCE, "crashlytics")
        self.assertEqual(a.MOUNT, "firebase-mcp")
        self.assertEqual(a.MIN_POLL, 900)
        self.assertGreaterEqual(a.MIN_POLL, 60)

    def test_snapshot_calls_top_issues_report_with_exact_args(self):
        rec = Recorder(SAMPLE)
        a.snapshot(rec, TARGET)
        self.assertEqual(rec.calls, [("crashlytics_get_report",
                                      {"project": PROJECT, "appId": APP,
                                       "report": "topIssues", "pageSize": 20})])

    def test_snapshot_parses_sample_and_survives_json(self):
        s = a.snapshot(Recorder(SAMPLE), TARGET)
        self.assertEqual(s, {"ref": APP, "issues": {ID1: T1, ID2: T2, ID3: T3}, "closed": False})
        self.assertEqual(json.loads(json.dumps(s)), s)

    def test_self_diff_is_empty(self):
        s = a.snapshot(Recorder(SAMPLE), TARGET)
        self.assertEqual(a.diff(s, s), [])

    def test_new_id_gives_exact_line(self):
        old = snap({ID1: T1})
        new = snap({ID1: T1, ID2: T2})
        self.assertEqual(a.diff(old, new),
                         ["new top issue on %s: %s (%s)" % (APP, T2, ID2)])

    def test_dropped_id_gives_no_line(self):
        old = snap({ID1: T1, ID2: T2})
        new = snap({ID1: T1})
        self.assertEqual(a.diff(old, new), [])

    def test_operator_change_is_not_filtered(self):
        old = snap({ID1: T1})
        new = snap({ID1: T1, ID2: T2}, actor="Alex Example")
        self.assertEqual(a.diff(old, new),
                         ["new top issue on %s: %s (%s)" % (APP, T2, ID2)])

    def test_open_record_is_not_closed(self):
        self.assertFalse(a.snapshot(Recorder(SAMPLE), TARGET)["closed"])

    def test_non_text_reply_is_record_not_found(self):
        with self.assertRaises(ValueError) as cm:
            a.snapshot(lambda tool, args: {"error": "not found"}, TARGET)
        self.assertEqual(str(cm.exception), "crashlytics: record not found: %s" % (TARGET,))

    def test_reply_without_issue_blocks_raises(self):
        with self.assertRaises(ValueError) as cm:
            a.snapshot(Recorder(NO_ISSUES), TARGET)
        self.assertEqual(str(cm.exception), "crashlytics: no issues parsed")


class CrashlyticsEngineTests(unittest.TestCase):
    def test_engine_emits_new_issue_line(self):
        old = snap({ID1: T1})
        watches = {"crash1": {"source": "crashlytics", "target": TARGET, "cursor": old}}
        lines, cursors = engine.poll_watches(
            watches, lambda adapter: Recorder(SAMPLE), now=10 ** 6, last={})
        self.assertEqual(lines, ["NEW crash1 src=crashlytics :: new top issue on %s: %s (%s)"
                                 % (APP, T2, ID2),
                                 "NEW crash1 src=crashlytics :: new top issue on %s: %s (%s)"
                                 % (APP, T3, ID3)])
        self.assertEqual(len(cursors), 1)
        self.assertTrue(cursors[0].startswith("CURSOR crash1 "))


if __name__ == "__main__":
    unittest.main()
