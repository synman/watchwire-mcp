"""stash adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import json, unittest
from watchwire_mcp.adapters import stash as a
from watchwire_mcp import engine


TARGET = {"project": "DEMO", "repo": "example-repo", "pr": 101}
REF = "DEMO/example-repo#101"


def reviewer(name, status):
    return {"status": status, "user": {"displayName": name, "name": name.lower()}}


def activity(aid, action, name):
    return {"id": aid, "action": action, "user": {"displayName": name}}


def pr_result(state="OPEN", version=1, reviewers=None, activities=None):
    return {
        "ok": True,
        "pull_request": {"id": 101, "state": state, "version": version, "updatedDate": 1796000000000,
                         "reviewers": reviewers if reviewers is not None else []},
        "activities": activities if activities is not None else [],
    }


# Trimmed to the shape of a real answer: two reviewers, one OPENED activity.
LIVE_SAMPLE = {
    "ok": True,
    "errors": [],
    "coverage": {"activity_limit": 5, "activity_start": 0, "isLastPage": True, "nextPageStart": None,
                 "truncated": False},
    "pull_request": {
        "id": 101, "state": "OPEN", "open": True, "closed": False, "version": 1,
        "updatedDate": 1796000000000,
        "reviewers": [reviewer("Rae Reviewer (Contractor)", "UNAPPROVED"),
                      reviewer("Rob Reviewer", "UNAPPROVED")],
    },
    "activities": [activity(6000001, "OPENED", "Ann Author (Contractor)")],
}


def comment_activity(aid, cid, name, replies=()):
    """A COMMENTED row as Stash returns it: a reply sits inside the parent and has no row of its own."""
    return {"id": aid, "action": "COMMENTED", "user": {"displayName": name},
            "comment": {"id": cid, "author": {"displayName": name}, "comments": list(replies)}}


def reply(cid, name, replies=()):
    return {"id": cid, "author": {"displayName": name}, "comments": list(replies)}


class Recorder:
    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return self.result


class StashReplyTest(unittest.TestCase):
    """The shape a live server returns: comment 700002 is nested under 700001."""

    def snap(self, replies=()):
        return a.snapshot(Recorder(pr_result(activities=[
            comment_activity(6000003, 700001, "Build Bot", replies)])), TARGET)

    def test_a_threaded_reply_is_recorded_though_it_has_no_activity_row(self):
        snap = self.snap([reply(700002, "Alex Example")])
        self.assertEqual(snap["replies"], {"700002": "REPLIED by Alex Example"})
        self.assertEqual(list(snap["activities"]), ["6000003"])

    def test_a_reply_to_a_reply_is_recorded(self):
        snap = self.snap([reply(1, "Ann", [reply(2, "Bob")])])
        self.assertEqual(snap["replies"], {"1": "REPLIED by Ann", "2": "REPLIED by Bob"})

    def test_a_new_reply_makes_one_line(self):
        lines = a.diff(self.snap(), self.snap([reply(700002, "Max Reviewer")]))
        self.assertEqual(lines, ["PR %s REPLIED by Max Reviewer" % REF])

    def test_a_known_reply_makes_no_line(self):
        both = [reply(700002, "Max Reviewer")]
        self.assertEqual(a.diff(self.snap(both), self.snap(both)), [])

    def test_a_snapshot_from_before_replies_were_tracked_is_the_baseline(self):
        old = self.snap()
        del old["replies"]
        self.assertEqual(a.diff(old, self.snap([reply(700002, "Alex Example")])), [])


class StashAdapterTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(a.SOURCE, "stash")
        self.assertEqual(a.MOUNT, "atlassian-mcp")
        self.assertEqual(a.MIN_POLL, 60)
        self.assertGreaterEqual(a.MIN_POLL, 60)

    def test_snapshot_calls_pull_request_tool_with_exact_args(self):
        rec = Recorder(pr_result())
        a.snapshot(rec, TARGET)
        self.assertEqual(rec.calls, [("atl_stash_get_pull_request", {
            "project_key": "DEMO", "repository_slug": "example-repo",
            "pull_request_id": "101", "activity_limit": 50})])

    def test_snapshot_of_trimmed_live_sample(self):
        snap = a.snapshot(Recorder(LIVE_SAMPLE), TARGET)
        self.assertEqual(snap, {
            "ref": REF, "state": "OPEN", "version": 1,
            "reviewers": {"Rae Reviewer (Contractor)": "UNAPPROVED", "Rob Reviewer": "UNAPPROVED"},
            "activities": {"6000001": "OPENED by Ann Author (Contractor)"},
            "replies": {},
            "closed": False,
        })

    def test_snapshot_survives_json(self):
        snap = a.snapshot(Recorder(LIVE_SAMPLE), TARGET)
        self.assertEqual(json.loads(json.dumps(snap)), snap)

    def test_snapshot_keeps_last_fifty_activities(self):
        acts = [activity(i, "COMMENTED", "x") for i in range(60)]
        snap = a.snapshot(Recorder(pr_result(activities=acts)), TARGET)
        self.assertEqual(len(snap["activities"]), 50)
        self.assertIn("59", snap["activities"])
        self.assertNotIn("9", snap["activities"])

    def test_diff_of_snapshot_with_itself_is_empty(self):
        snap = a.snapshot(Recorder(LIVE_SAMPLE), TARGET)
        self.assertEqual(a.diff(snap, snap), [])

    def test_diff_new_activity_line(self):
        old = a.snapshot(Recorder(LIVE_SAMPLE), TARGET)
        acts = LIVE_SAMPLE["activities"] + [activity(6000002, "APPROVED", "Rob Reviewer")]
        new = a.snapshot(Recorder(pr_result(reviewers=LIVE_SAMPLE["pull_request"]["reviewers"],
                                            activities=acts)), TARGET)
        self.assertEqual(a.diff(old, new), ["PR %s APPROVED by Rob Reviewer" % REF])

    def test_diff_reviewer_status_line(self):
        old = a.snapshot(Recorder(LIVE_SAMPLE), TARGET)
        revs = [reviewer("Rae Reviewer (Contractor)", "UNAPPROVED"), reviewer("Rob Reviewer", "APPROVED")]
        new = a.snapshot(Recorder(pr_result(reviewers=revs,
                                            activities=LIVE_SAMPLE["activities"])), TARGET)
        self.assertEqual(a.diff(old, new),
                         ["PR %s Rob Reviewer review: UNAPPROVED → APPROVED" % REF])

    def test_diff_state_line(self):
        old = a.snapshot(Recorder(LIVE_SAMPLE), TARGET)
        new = a.snapshot(Recorder(pr_result(state="MERGED", version=2,
                                            reviewers=LIVE_SAMPLE["pull_request"]["reviewers"],
                                            activities=LIVE_SAMPLE["activities"])), TARGET)
        self.assertEqual(a.diff(old, new), ["PR %s state: OPEN → MERGED" % REF])

    def test_operator_change_keeps_its_line(self):
        old = a.snapshot(Recorder(pr_result()), TARGET)
        acts = [activity(9001, "APPROVED", "Alex Example")]
        new = a.snapshot(Recorder(pr_result(activities=acts)), TARGET)
        self.assertEqual(a.diff(old, new), ["PR %s APPROVED by Alex Example" % REF])

    def test_closed_states(self):
        self.assertTrue(a.snapshot(Recorder(pr_result(state="MERGED")), TARGET)["closed"])
        self.assertTrue(a.snapshot(Recorder(pr_result(state="DECLINED")), TARGET)["closed"])
        self.assertFalse(a.snapshot(Recorder(pr_result(state="OPEN")), TARGET)["closed"])

    def test_record_not_found_raises(self):
        missing = {"ok": False, "pull_request": None, "errors": ["404"]}
        with self.assertRaises(ValueError) as ctx:
            a.snapshot(Recorder(missing), TARGET)
        self.assertEqual(str(ctx.exception), "stash: record not found: " + REF)

    def test_engine_end_to_end_reports_reviewer_change(self):
        armed = a.snapshot(Recorder(LIVE_SAMPLE), TARGET)
        revs = [reviewer("Rae Reviewer (Contractor)", "UNAPPROVED"), reviewer("Rob Reviewer", "APPROVED")]
        changed = Recorder(pr_result(reviewers=revs, activities=LIVE_SAMPLE["activities"]))
        watches = {"w1": {"source": "stash", "target": TARGET, "owner": None, "expires": None,
                          "cursor": armed, "closed": False, "stopped": None}}
        lines, cursors = engine.poll_watches(watches, lambda adapter: changed, 1000, {})
        self.assertEqual(lines, ["NEW w1 src=stash :: PR %s Rob Reviewer review: UNAPPROVED → APPROVED"
                                 % REF])
        self.assertEqual(len(cursors), 1)


class ReviewerAddedTest(unittest.TestCase):
    def test_added_reviewers_give_one_line_each_sorted_by_name(self):
        old = a.snapshot(Recorder(pr_result()), TARGET)
        revs = [reviewer("Zed Z", "UNAPPROVED"), reviewer("Al A", "APPROVED")]
        new = a.snapshot(Recorder(pr_result(reviewers=revs)), TARGET)
        self.assertEqual(a.diff(old, new), ["PR %s reviewer added: Al A (APPROVED)" % REF,
                                            "PR %s reviewer added: Zed Z (UNAPPROVED)" % REF])


if __name__ == "__main__":
    unittest.main()
