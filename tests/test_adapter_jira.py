"""jira adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import copy, json, unittest
from watchwire_mcp.adapters import SignInFailed, jira as a
from watchwire_mcp import engine


KEY = "DEMO-1"
UPDATED = "2030-01-01T02:00:00.000+0000"
C1 = ("1000019", "Alex Example", "2030-01-01T01:00:00.000+0000")
C2 = ("1000042", "Alex Example", "2030-01-01T01:30:00.000+0000")


def comment(cid, who, created):
    return {"id": cid, "author": {"displayName": who}, "created": created}


def response(comments=(C1, C2), status="New", category="new", assignee=None, updated=UPDATED):
    """A get_issue result: the issue sits under issue.fields."""
    return {
        "ok": True,
        "issue": {
            "key": KEY,
            "fields": {
                "assignee": None if assignee is None else {"displayName": assignee},
                "comment": {"comments": [comment(*c) for c in comments], "total": len(comments)},
                "status": {"name": status, "statusCategory": {"key": category}},
                "summary": "trimmed",
                "updated": updated,
            },
        },
    }


def snap(**kw):
    return a.snapshot(lambda tool, args: response(**kw), {"key": KEY})


class Recorder:
    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return self.result


class TestConstants(unittest.TestCase):
    def test_source_mount_and_min_poll(self):
        self.assertEqual(a.SOURCE, "jira")
        self.assertEqual(a.MOUNT, "atlassian-mcp")
        self.assertEqual(a.MIN_POLL, 60)
        self.assertGreaterEqual(a.MIN_POLL, 60)


class TestSnapshot(unittest.TestCase):
    def test_reads_exact_tool_and_arguments(self):
        rec = Recorder(response())
        a.snapshot(rec, {"key": KEY})
        self.assertEqual(rec.calls, [("atl_jira_get_issue", {
            "issue_key": KEY, "fields": "summary,status,assignee,updated,comment"})])

    def test_trimmed_live_sample(self):
        got = snap()
        self.assertEqual(got, {
            "key": KEY,
            "updated": UPDATED,
            "status": "New",
            "assignee": None,
            "comments": {"1000019": "Alex Example at 2030-01-01T01:00:00.000+0000",
                         "1000042": "Alex Example at 2030-01-01T01:30:00.000+0000"},
            "closed": False,
        })
        self.assertEqual(json.loads(json.dumps(got)), got)

    def test_closed_when_status_category_is_done(self):
        self.assertTrue(snap(status="Done", category="done")["closed"])

    def test_assignee_display_name(self):
        self.assertEqual(snap(assignee="Mia Commenter")["assignee"], "Mia Commenter")

    def test_comments_capped_at_last_fifty(self):
        many = [("c%d" % i, "Alex Example", "2026-12-04T10:00:%02d.000-0500" % (i % 60)) for i in range(60)]
        got = snap(comments=many)["comments"]
        self.assertEqual(len(got), 50)
        self.assertNotIn("c0", got)
        self.assertIn("c59", got)

    def test_record_not_found_raises(self):
        with self.assertRaises(ValueError) as ctx:
            a.snapshot(lambda tool, args: {"ok": False, "issue": None}, {"key": "DEMO-9"})
        self.assertEqual(str(ctx.exception), "jira: record not found: DEMO-9")

    def test_a_missing_issue_under_a_failed_sign_in_is_not_called_not_found(self):
        seen = []

        def call(tool, args):
            seen.append(tool)
            if tool == "atl_readiness":
                return {"components": {"jira": {"classification": "authentication_failed"}}}
            return {"ok": False}

        with self.assertRaises(SignInFailed) as ctx:
            a.snapshot(call, {"key": "DEMO-9"})
        self.assertEqual(str(ctx.exception), "jira: sign-in failed")
        self.assertEqual(seen, ["atl_jira_get_issue", "atl_readiness"])

    def test_a_working_sign_in_leaves_the_issue_not_found(self):
        for state in ("available", "permission_denied"):
            with self.assertRaises(ValueError) as ctx:
                a.snapshot(lambda tool, args: {"components": {"jira": {"classification": state}}}, {"key": "DEMO-9"})
            self.assertEqual(str(ctx.exception), "jira: record not found: DEMO-9")

    def test_text_answer_raises_not_found(self):
        with self.assertRaises(ValueError):
            a.snapshot(lambda tool, args: "issue does not exist", {"key": "DEMO-9"})


class TestDiff(unittest.TestCase):
    def test_self_diff_is_empty(self):
        s = snap()
        self.assertEqual(a.diff(s, s), [])

    def test_new_comment_line(self):
        old = snap(comments=[C1])
        new = snap(comments=[C1, C2])
        self.assertEqual(a.diff(old, new),
                         [KEY + " comment by Alex Example at 2030-01-01T01:30:00.000+0000"])

    def test_status_change_line(self):
        old = snap()
        new = snap(status="In Progress", category="indeterminate")
        self.assertEqual(a.diff(old, new), [KEY + " status: New → In Progress"])

    def test_assignee_change_line(self):
        old = snap()
        new = snap(assignee="Alex Example")
        self.assertEqual(a.diff(old, new), [KEY + " assignee: None → Alex Example"])

    def test_bare_update_gives_no_line(self):
        old = snap()
        new = snap(updated="2026-12-04T13:00:00.000-0500")
        self.assertEqual(a.diff(old, new), [])

    def test_updated_line_suppressed_when_another_line_exists(self):
        old = snap()
        new = snap(status="Done", category="done", updated="2026-12-04T13:00:00.000-0500")
        self.assertEqual(a.diff(old, new), [KEY + " status: New → Done"])

    def test_operator_change_keeps_its_line(self):
        old = snap()
        new = snap(comments=[C1, C2, ("1000100", "Alex Example", "2026-12-04T14:00:00.000-0500")])
        lines = a.diff(old, new)
        self.assertEqual(len(lines), 1)
        self.assertIn("Alex Example", lines[0])

    def test_other_author_line_kept(self):
        old = snap(comments=[C1])
        new = snap(comments=[C1, ("1000101", "Mia Commenter", "2026-12-04T15:00:00.000-0500")])
        self.assertEqual(a.diff(old, new),
                         [KEY + " comment by Mia Commenter at 2026-12-04T15:00:00.000-0500"])


class TestEngineEndToEnd(unittest.TestCase):
    def test_changed_snapshot_gives_new_line(self):
        old_snap = snap(comments=[C1])
        changed = copy.deepcopy(response(comments=[C1, C2]))
        watches = {"w1": {"source": "jira", "target": {"key": KEY}, "cursor": old_snap}}
        rec = Recorder(changed)
        lines, cursors = engine.poll_watches(watches, lambda adapter: rec, now=1000.0, last={})
        self.assertEqual(lines, ["NEW w1 src=jira :: " + KEY
                                 + " comment by Alex Example at 2030-01-01T01:30:00.000+0000"])
        self.assertEqual(len(cursors), 1)
        self.assertEqual(rec.calls[0][0], "atl_jira_get_issue")


if __name__ == "__main__":
    unittest.main()
