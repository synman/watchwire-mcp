"""github adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import json, os, unittest
from unittest import mock

import pytest
from watchwire_mcp.adapters import github as a
from watchwire_mcp import engine


REPO, PR, HEAD = "example-org/example-web", 42, "0123456789abcdef0123456789abcdef01234567"
BASE = "repos/%s" % REPO
PR_PATH = "%s/pulls/%d?per_page=100" % (BASE, PR)
REV_PATH = "%s/pulls/%d/reviews?per_page=100" % (BASE, PR)
COM_PATH = "%s/pulls/%d/comments?per_page=100" % (BASE, PR)
ISS_PATH = "%s/issues/%d/comments?per_page=100" % (BASE, PR)
CHK_PATH = "%s/commits/%s/check-runs?per_page=100" % (BASE, HEAD)
TARGET = {"repo": REPO, "pr": PR}

PR_JSON = {"number": PR, "state": "open", "merged": False, "head": {"sha": HEAD}}
REVIEWS = [{"id": 6000000001, "state": "COMMENTED", "user": {"login": "review-helper[bot]"}}]
ISSUE_COMMENTS = [{"id": 7000000001, "user": {"login": "github-actions[bot]"}},
                  {"id": 7000000002, "user": {"login": "octo-user"}}]
CHECK_PAIRS = [("label", "success"), ("bot-review", "success"),
               ("test", "success"), ("build", "success"), ("lint", "success"),
               ("types", "success"), ("deps-scan", "success"),
               ("deps-watch", "skipped"), ("branch-name", "success"),
               ("integration", "success"), ("changes", "success"),
               ("analyze", "success")]
CHECK_RUNS = [{"name": n, "status": "completed", "conclusion": c} for n, c in CHECK_PAIRS]


def routes(**over):
    r = {PR_PATH: PR_JSON, REV_PATH: REVIEWS, COM_PATH: [], ISS_PATH: ISSUE_COMMENTS,
         CHK_PATH: {"total_count": len(CHECK_RUNS), "check_runs": CHECK_RUNS}}
    r.update(over)
    return r


class Fake:
    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        val = self.table[tool]
        if isinstance(val, Exception):
            raise val
        return val


def snap(**over):
    return a.snapshot(Fake(routes(**over)), TARGET)


class ConstantsTest(unittest.TestCase):
    def test_contract_values(self):
        self.assertEqual(a.SOURCE, "github")
        self.assertIsNone(a.MOUNT)
        self.assertEqual(a.MIN_POLL, 60)
        self.assertGreaterEqual(a.MIN_POLL, 60)


class SnapshotTest(unittest.TestCase):
    def test_reads_exact_paths_with_empty_args(self):
        fake = Fake(routes())
        a.snapshot(fake, TARGET)
        self.assertEqual(fake.calls, [(PR_PATH, {}), (REV_PATH, {}), (COM_PATH, {}),
                                      (ISS_PATH, {}), (CHK_PATH, {})])

    def test_sample_snapshot_is_exact_and_json_safe(self):
        s = snap()
        self.assertEqual(s, {
            "pr": PR, "state": "open", "merged": False, "head": HEAD,
            "reviews": {"6000000001": "COMMENTED by review-helper[bot]"},
            "comments": {},
            "issue_comments": {"7000000001": "comment by github-actions[bot]",
                               "7000000002": "comment by octo-user"},
            "checks": dict(CHECK_PAIRS), "closed": False})
        self.assertEqual(json.loads(json.dumps(s)), s)

    def test_closed_and_keeps_last_50(self):
        many = [{"id": i, "state": "COMMENTED", "user": {"login": "x"}} for i in range(60)]
        s = snap(**{PR_PATH: dict(PR_JSON, state="closed", merged=True), REV_PATH: many})
        self.assertTrue(s["closed"])
        self.assertTrue(s["merged"])
        self.assertEqual(len(s["reviews"]), 50)
        self.assertNotIn("0", s["reviews"])
        self.assertIn("59", s["reviews"])

    def test_not_found_raises_value_error(self):
        with self.assertRaises(ValueError) as cm:
            snap(**{PR_PATH: RuntimeError("gh api x: gh: Not Found (HTTP 404)")})
        self.assertIn("github: record not found", str(cm.exception))

    def test_rate_limit_propagates_as_runtime_error(self):
        with self.assertRaises(RuntimeError) as cm:
            snap(**{PR_PATH: RuntimeError("gh api x: HTTP 429")})
        self.assertIn("429", str(cm.exception))


class DefaultCallTest(unittest.TestCase):
    def test_success_parses_stdout(self):
        done = mock.Mock(returncode=0, stdout='{"ok": 1}', stderr="")
        with mock.patch.object(a.subprocess, "run", return_value=done) as run:
            self.assertEqual(a.default_call("repos/x", {}), {"ok": 1})
        run.assert_called_once_with(["gh", "api", "--paginate", "--slurp", "repos/x"],
                                    capture_output=True, text=True, timeout=60)

    def test_failure_keeps_stderr_text(self):
        done = mock.Mock(returncode=1, stdout="", stderr="HTTP 429 " + "x" * 300)
        with mock.patch.object(a.subprocess, "run", return_value=done):
            with self.assertRaises(RuntimeError) as cm:
                a.default_call("repos/x", {})
        self.assertTrue(str(cm.exception).startswith("gh api repos/x: HTTP 429"))
        self.assertEqual(len(str(cm.exception)), len("gh api repos/x: ") + 200)


class DiffTest(unittest.TestCase):
    def setUp(self):
        self.old = snap()

    def test_self_diff_is_empty(self):
        self.assertEqual(a.diff(self.old, self.old), [])

    def test_new_review_line(self):
        new = snap(**{REV_PATH: REVIEWS + [{"id": 1, "state": "APPROVED", "user": {"login": "bob"}}]})
        self.assertEqual(a.diff(self.old, new), ["PR #42 APPROVED by bob"])

    def test_new_review_comment_line(self):
        new = snap(**{COM_PATH: [{"id": 9, "user": {"login": "carol"}}]})
        self.assertEqual(a.diff(self.old, new), ["PR #42 review comment by carol"])

    def test_operator_issue_comment_is_not_filtered(self):
        old = snap(**{ISS_PATH: ISSUE_COMMENTS[:1]})
        self.assertEqual(a.diff(old, self.old), ["PR #42 comment by octo-user"])

    def test_head_change_line(self):
        new_chk = "%s/commits/abcdef1234567/check-runs?per_page=100" % BASE
        new = snap(**{PR_PATH: dict(PR_JSON, head={"sha": "abcdef1234567"}),
                      new_chk: {"check_runs": CHECK_RUNS}})
        self.assertIn("PR #42 new head abcdef1", a.diff(self.old, new))

    def test_check_change_line(self):
        runs = [dict(r) for r in CHECK_RUNS]
        runs[2]["conclusion"] = "failure"
        new = snap(**{CHK_PATH: {"check_runs": runs}})
        self.assertEqual(a.diff(self.old, new), ["PR #42 check test: success → failure"])

    def test_merge_gives_no_diff_line(self):
        new = snap(**{PR_PATH: dict(PR_JSON, state="closed", merged=True)})
        self.assertEqual(a.diff(self.old, new), [])

    def test_closed_note_names_merge_or_close(self):
        self.assertEqual(a.closed_note(snap(**{PR_PATH: dict(PR_JSON, state="closed", merged=True)})),
                         "PR #42 merged")
        self.assertEqual(a.closed_note(snap(**{PR_PATH: dict(PR_JSON, state="closed", merged=False)})),
                         "PR #42 closed without merge")


class EngineTest(unittest.TestCase):
    def test_engine_emits_new_line_for_armed_cursor(self):
        old = snap()
        table = routes(**{REV_PATH: REVIEWS + [{"id": 2, "state": "CHANGES_REQUESTED", "user": {"login": "dan"}}]})
        watches = {"w1": {"source": "github", "target": TARGET, "cursor": old}}
        lines, cursors = engine.poll_watches(watches, lambda adapter: Fake(table), 1000, {})
        self.assertEqual(lines, ["NEW w1 src=github :: PR #42 CHANGES_REQUESTED by dan"])
        self.assertEqual(len(cursors), 1)

    def test_merge_is_one_closed_line(self):
        table = routes(**{PR_PATH: dict(PR_JSON, state="closed", merged=True)})
        watches = {"w1": {"source": "github", "target": TARGET, "cursor": snap()}}
        lines, cursors = engine.poll_watches(watches, lambda adapter: Fake(table), 1000, {})
        self.assertEqual(lines, ["CLOSED w1 src=github :: PR #42 merged; watch ended"])
        self.assertEqual(len(cursors), 1)


class PaginatedCallTest(unittest.TestCase):
    def call_with_pages(self, pages):
        done = mock.Mock(returncode=0, stdout=json.dumps(pages), stderr="")
        with mock.patch.object(a.subprocess, "run", return_value=done) as run:
            result = a.default_call("repos/x", {})
        return result, run.call_args[0][0]

    def test_two_list_pages_concatenate(self):
        result, _ = self.call_with_pages([[{"id": 1}], [{"id": 2}]])
        self.assertEqual(result, [{"id": 1}, {"id": 2}])

    def test_two_check_run_pages_merge(self):
        result, _ = self.call_with_pages([{"check_runs": [{"name": "a"}]}, {"check_runs": [{"name": "b"}]}])
        self.assertEqual(result, {"check_runs": [{"name": "a"}, {"name": "b"}]})

    def test_one_object_page_returns_the_object(self):
        result, _ = self.call_with_pages([{"number": 42}])
        self.assertEqual(result, {"number": 42})

    def test_any_other_multi_page_shape_gives_the_first_page(self):
        result, _ = self.call_with_pages([{"a": 1}, {"b": 2}])
        self.assertEqual(result, {"a": 1})

    def test_one_check_run_page_comes_back_whole(self):
        page = {"total_count": 1, "check_runs": [{"name": "a"}]}
        result, _ = self.call_with_pages([page])
        self.assertEqual(result, page)

    def test_zero_pages_give_an_empty_list(self):
        result, _ = self.call_with_pages([])
        self.assertEqual(result, [])

    def test_a_non_list_reply_is_returned_as_it_is(self):
        done = mock.Mock(returncode=0, stdout='{"ok": 1}', stderr="")
        with mock.patch.object(a.subprocess, "run", return_value=done):
            self.assertEqual(a.default_call("repos/x", {}), {"ok": 1})

    def test_argv_paginates_and_slurps(self):
        _, argv = self.call_with_pages([{"number": 1}])
        self.assertEqual(argv, ["gh", "api", "--paginate", "--slurp", "repos/x"])


RELEASES = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "github_releases.json")))
RELEASE_PATH = "%s/releases?per_page=100" % BASE
RELEASE_TARGET = {"repo": REPO, "kind": "release"}
ISSUE = 42
ISSUE_PATH = "%s/issues/%d?per_page=100" % (BASE, ISSUE)
ISSUE_COM_PATH = "%s/issues/%d/comments?per_page=100" % (BASE, ISSUE)
ISSUE_TARGET = {"repo": REPO, "kind": "issue", "issue": ISSUE}
ISSUE_COMMENTS_TWO = [{"id": 1, "user": {"login": "a"}}, {"id": 2, "user": {"login": "b"}}]


def release_snap(tag, tags=()):
    return {"kind": "release", "repo": REPO, "tag": tag, "tags": list(tags), "closed": False}


def issue_snap(comments, state="open"):
    return {"kind": "issue", "issue": ISSUE, "state": state, "comments": comments,
            "closed": state == "closed"}


class KindTargetTest(unittest.TestCase):
    def test_no_kind_and_pr_kind_give_the_same_snapshot(self):
        self.assertEqual(a.snapshot(Fake(routes()), {"repo": REPO, "kind": "pr", "pr": PR}), snap())
        self.assertEqual(a.diff(snap(), a.snapshot(Fake(routes()), {"repo": REPO, "kind": "pr", "pr": PR})), [])

    def test_snapshot_checks_target_before_any_call(self):
        fake = Fake({})
        with self.assertRaises(ValueError) as cm:
            a.snapshot(fake, {"repo": REPO, "kind": "bogus"})
        self.assertEqual(str(cm.exception), "github kind must be pr, release, issue or repo")
        self.assertEqual(fake.calls, [])


REFUSAL_CASES = [
    ({"repo": REPO, "kind": "mr", "pr": 1}, "github kind must be pr, release, issue or repo"),
    ({"repo": REPO}, "github pr watch needs pr"),
    ({"repo": REPO, "kind": "pr"}, "github pr watch needs pr"),
    ({"repo": REPO, "kind": "issue"}, "github issue watch needs issue"),
    ({"repo": REPO, "kind": "issue", "issue": "4x"}, "github issue must be a number"),
    ({"repo": REPO, "pr": PR, "issue": 3}, "github pr watch takes no issue"),
    ({"repo": REPO, "kind": "issue", "issue": 3, "pr": PR}, "github issue watch takes no pr"),
    ({"repo": REPO, "kind": "release", "pr": PR}, "github release watch takes no pr"),
    ({"repo": REPO, "kind": "release", "issue": 3}, "github release watch takes no issue"),
]
REFUSAL_IDS = ["bad-kind", "pr-missing", "pr-kind-missing", "issue-missing", "issue-not-number",
               "pr-takes-no-issue", "issue-takes-no-pr", "release-takes-no-pr", "release-takes-no-issue"]


@pytest.mark.parametrize("target, text", REFUSAL_CASES, ids=REFUSAL_IDS)
def test_check_target_refuses_with_exact_text(target, text):
    with pytest.raises(ValueError) as cm:
        a.check_target(target)
    assert str(cm.value) == text


BAD_TARGET_CASES = [
    ({"repo": "../../user", "pr": PR}, "github repo must be owner/name"),
    ({"repo": "a/..", "pr": PR}, "github repo must be owner/name"),
    ({"repo": 7, "pr": PR}, "github repo must be owner/name"),
    ({"pr": PR}, "github repo must be owner/name"),
    ({"repo": REPO, "pr": "1/../../x"}, "github pr must be a number"),
]


@pytest.mark.parametrize("target, text", BAD_TARGET_CASES,
                         ids=["repo-traversal", "repo-dotdot-name", "repo-not-str", "repo-missing",
                              "pr-traversal"])
def test_check_target_refuses_bad_repo_or_pr(target, text):
    with pytest.raises(ValueError) as cm:
        a.check_target(target)
    assert str(cm.value) == text


@pytest.mark.parametrize("target", [{"repo": REPO, "pr": 12}, {"repo": REPO, "pr": "12"}],
                         ids=["pr-int", "pr-str"])
def test_check_target_accepts_numeric_pr_in_either_form(target):
    a.check_target(target)


@pytest.mark.parametrize("target", [{"repo": REPO, "pr": PR}, {"repo": REPO, "kind": "pr", "pr": PR},
                                    RELEASE_TARGET, ISSUE_TARGET],
                         ids=["pr-no-kind", "pr-kind", "release", "issue"])
def test_check_target_passes_valid_target(target):
    a.check_target(target)


class ReleaseTest(unittest.TestCase):
    def test_newest_stable_release_is_the_tag(self):
        self.assertEqual(a.snapshot(Fake({RELEASE_PATH: RELEASES}), RELEASE_TARGET),
                         release_snap("v2", ["v2", "v1"]))

    def test_reads_exact_path_with_empty_args(self):
        fake = Fake({RELEASE_PATH: RELEASES})
        a.snapshot(fake, RELEASE_TARGET)
        self.assertEqual(fake.calls, [(RELEASE_PATH, {})])

    def test_no_stable_release_gives_none(self):
        only_draft = [{"tag_name": "v3", "draft": True, "prerelease": False}]
        self.assertEqual(a.snapshot(Fake({RELEASE_PATH: only_draft}), RELEASE_TARGET), release_snap(None))
        self.assertEqual(a.snapshot(Fake({RELEASE_PATH: []}), RELEASE_TARGET), release_snap(None))

    def test_not_found_raises_value_error(self):
        with self.assertRaises(ValueError) as cm:
            a.snapshot(Fake({RELEASE_PATH: RuntimeError("gh api x: gh: Not Found (HTTP 404)")}), RELEASE_TARGET)
        self.assertIn("github: record not found", str(cm.exception))

    def test_diff_publishes_only_a_new_stable_tag(self):
        v1, v2, none = release_snap("v1"), release_snap("v2"), release_snap(None)
        self.assertEqual(a.diff(v1, v2), ["Release %s v2 published" % REPO])
        self.assertEqual(a.diff(v2, v2), [])
        self.assertEqual(a.diff(none, v1), ["Release %s v1 published" % REPO])
        self.assertEqual(a.diff(v1, none), [])

    def test_a_release_never_closes(self):
        self.assertFalse(release_snap("v2")["closed"])


class IssueTest(unittest.TestCase):
    def issue_table(self, issue=None, comments=None):
        return {ISSUE_PATH: issue or {"number": ISSUE, "state": "open"},
                ISSUE_COM_PATH: ISSUE_COMMENTS_TWO if comments is None else comments}

    def test_snapshot_reads_exact_paths_and_keys_comments_by_id(self):
        fake = Fake(self.issue_table())
        s = a.snapshot(fake, ISSUE_TARGET)
        self.assertEqual(fake.calls, [(ISSUE_PATH, {}), (ISSUE_COM_PATH, {})])
        self.assertEqual(s, issue_snap({"1": "comment by a", "2": "comment by b"}))
        self.assertEqual(json.loads(json.dumps(s)), s)

    def test_closed_issue_snapshot(self):
        s = a.snapshot(Fake(self.issue_table(issue={"number": ISSUE, "state": "closed"})), ISSUE_TARGET)
        self.assertTrue(s["closed"])
        self.assertEqual(a.closed_note(s), "Issue #42 closed")

    def test_not_found_raises_value_error(self):
        with self.assertRaises(ValueError) as cm:
            a.snapshot(Fake({ISSUE_PATH: RuntimeError("gh api x: gh: Not Found (HTTP 404)")}), ISSUE_TARGET)
        self.assertIn("github: record not found", str(cm.exception))

    def test_diff_gives_one_line_per_new_comment(self):
        old = issue_snap({"1": "comment by a", "2": "comment by b"})
        new = issue_snap({"1": "comment by a", "2": "comment by b", "3": "comment by c"})
        self.assertEqual(a.diff(old, new), ["Issue #42 comment by c"])

    def test_closed_issue_wakes_one_closed_line(self):
        cursor = issue_snap({"1": "comment by a", "2": "comment by b"})
        table = self.issue_table(issue={"number": ISSUE, "state": "closed"})
        watches = {"w1": {"source": "github", "target": ISSUE_TARGET, "cursor": cursor}}
        lines, cursors = engine.poll_watches(watches, lambda adapter: Fake(table), 1000, {})
        self.assertEqual(lines, ["CLOSED w1 src=github :: Issue #42 closed; watch ended"])
        self.assertEqual(len(cursors), 1)


class ReleaseTagsTest(unittest.TestCase):
    def test_snapshot_keeps_at_most_fifty_stable_tags_in_answer_order(self):
        releases = [{"tag_name": "t%d" % i, "draft": False, "prerelease": False} for i in range(60)]
        s = a.snapshot(Fake({RELEASE_PATH: releases}), RELEASE_TARGET)
        self.assertEqual(s["tags"], ["t%d" % i for i in range(50)])


RELEASE_DIFF_CASES = [
    (release_snap("v2", ["v2", "v1"]), release_snap("v1", ["v1"]), []),
    (release_snap("v1", ["v1"]), release_snap("v2", ["v2", "v1"]), ["Release %s v2 published" % REPO]),
]


@pytest.mark.parametrize("old, new, expected", RELEASE_DIFF_CASES,
                         ids=["newest-deleted-falls-back", "new-release-published"])
def test_release_diff_is_silent_for_a_tag_already_seen(old, new, expected):
    assert a.diff(old, new) == expected


if __name__ == "__main__":
    unittest.main()
