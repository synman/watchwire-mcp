"""The github repo kind: a fake call and made-up samples, the engine end to end. No network."""
import copy
import json
import types

import pytest
from watchwire_mcp import engine, poller, watch
from watchwire_mcp.adapters import github as a

REPO = "example-org/widgets"
ALL = {"repo": REPO, "kind": "repo", "events": list(a.EVENTS)}


def path(read):
    text, limit = a.READS[read]
    return "repos/%s/%s" % (REPO, text % limit)


def issue(number, title="It breaks", who="reader", pr=False):
    out = {"number": number, "title": title, "user": {"login": who}}
    return dict(out, pull_request={}) if pr else out


def comment(cid, number, who="reader"):
    return {"id": cid, "user": {"login": who}, "issue_url": "https://api.example.com/issues/%d" % number}


def review(cid, number, who="reader"):
    return {"id": cid, "user": {"login": who}, "pull_request_url": "https://api.example.com/pulls/%d" % number}


def change(cid, number, event="closed", who="reader", pull=None):
    record = {"number": number, "title": "It breaks"}
    if pull is not None:
        record["pull_request"] = pull
    return {"id": cid, "event": event, "actor": {"login": who}, "issue": record}


def release(rid, tag, at, pre=False, draft=False, who="maker"):
    return {"id": rid, "tag_name": tag, "published_at": at, "prerelease": pre, "draft": draft, "author": {"login": who}}


START = {"opened": [issue(7), issue(6, pr=True)], "comments": [comment(100, 7)], "review_comments": [review(50, 6)],
         "changes": [change(900, 5)], "releases": [release(1, "1.0.0", "2026-01-01T00:00:00Z")]}


class Repo:
    """A repository whose lists a test changes between polls."""

    def __init__(self):
        self.lists, self.calls = copy.deepcopy(START), []

    def __call__(self, tool, args):
        assert args == {"one_page": True}
        self.calls.append(tool)
        return next(self.lists[read] for read in a.READS if path(read) == tool)

    def add(self, read, *items):
        self.lists[read] = list(items) + self.lists[read]


class Watch:
    """One watch on the engine, polled as the service polls it."""

    def __init__(self, repo, target=ALL):
        self.repo, self.now, self.last, self.fails = repo, 1000, {}, {}
        self.watches = {"w": {"source": "github", "target": target, "cursor": None}}
        assert self.poll() == []

    def poll(self, later=300):
        self.now += later
        lines, cursors = engine.poll_watches(self.watches, lambda _a: self.repo, self.now, self.last,
                                             transient=watch.watch_transient, fails=self.fails)
        for line in cursors:
            payload = engine.decode(line.split(" ", 2)[2]) if hasattr(engine, "decode") else json.loads(line.split(" ", 2)[2])
            self.watches["w"].update(payload)
        return [line.split(" :: ", 1)[1] for line in lines]


def test_each_event_gives_one_line_once():
    repo = Repo()
    w = Watch(repo)
    repo.add("opened", issue(9, "Add a lid", "helper", pr=True), issue(8, "No lid"))
    repo.add("comments", comment(101, 8))
    repo.add("review_comments", review(51, 9))
    repo.add("changes", change(903, 4, pull={"merged_at": None}), change(902, 6, pull={"merged_at": "2026-01-02T00:00:00Z"}),
             change(901, 7))
    repo.add("releases", release(3, "1.1.0rc1", "2026-01-03T00:00:00Z", pre=True), release(2, "1.0.1", "2026-01-02T00:00:00Z"))
    assert w.poll() == [
        "Issue #8 opened by reader: No lid", "PR #9 opened by helper: Add a lid",
        "Comment on #8 by reader", "Review comment on PR #9 by reader",
        "Issue #7 closed by reader: It breaks", "PR #6 merged by reader: It breaks",
        "PR #4 closed without merge by reader: It breaks",
        "Release 1.0.1 published by maker", "Prerelease 1.1.0rc1 published by maker"]
    assert w.poll() == []


def test_the_default_events_are_new_issues_new_pull_requests_and_stable_releases():
    repo = Repo()
    w = Watch(repo, {"repo": REPO, "kind": "repo"})
    repo.add("opened", issue(9, pr=True), issue(8))
    repo.add("comments", comment(101, 8))
    repo.add("releases", release(3, "1.1.0rc1", "2026-01-03T00:00:00Z", pre=True), release(2, "1.0.1", "2026-01-02T00:00:00Z"))
    assert w.poll() == ["Issue #8 opened by reader: It breaks", "PR #9 opened by reader: It breaks",
                        "Release 1.0.1 published by maker"]
    assert set(repo.calls) == {path("opened"), path("releases")}


def test_an_event_not_asked_for_on_a_shared_list_is_silent():
    repo = Repo()
    w = Watch(repo, dict(ALL, events=["issue_opened"]))
    repo.add("opened", issue(8, pr=True))
    assert w.poll() == []


def test_the_first_of_anything_in_an_empty_repository_wakes():
    repo = Repo()
    repo.lists = {read: [] for read in a.READS}
    w = Watch(repo)
    repo.add("opened", issue(1))
    repo.add("releases", release(1, "0.1", "2026-01-01T00:00:00Z"))
    assert w.poll() == ["Issue #1 opened by reader: It breaks", "Release 0.1 published by maker"]


def test_a_skipped_actor_wakes_nobody_and_everyone_else_still_does():
    repo = Repo()
    w = Watch(repo, dict(ALL, skip_actors=["Maker", "ci[bot]"]))
    repo.add("comments", comment(103, 7, "ci[bot]"), comment(102, 7), comment(101, 7, "maker"))
    assert w.poll() == ["Comment on #7 by reader"]


def test_a_deleted_record_does_not_wake_for_the_old_one_that_moves_up():
    repo = Repo()
    w = Watch(repo)
    repo.lists["comments"] = [comment(99, 3)]
    assert w.poll() == []
    repo.add("comments", comment(101, 7))
    assert w.poll() == ["Comment on #7 by reader"]


def test_the_mark_survives_an_emptied_list():
    repo = Repo()
    w = Watch(repo)
    repo.lists["comments"] = []
    assert w.poll() == []
    repo.lists["comments"] = [comment(99, 3)]
    assert w.poll() == []


def test_a_prerelease_made_stable_wakes_though_it_is_old():
    repo = Repo()
    repo.add("releases", release(3, "1.2.0", "2026-01-05T00:00:00Z"), release(2, "1.1.0", "2026-01-03T00:00:00Z", pre=True))
    w = Watch(repo, {"repo": REPO, "kind": "repo"})
    repo.lists["releases"][1]["prerelease"] = False
    assert w.poll() == ["Release 1.1.0 published by maker"]
    assert w.poll() == []


def test_a_draft_release_wakes_only_when_published():
    repo = Repo()
    w = Watch(repo)
    repo.add("releases", release(2, "1.0.1", None, draft=True))
    assert w.poll() == []
    repo.lists["releases"][0].update(draft=False, published_at="2026-01-02T00:00:00Z")
    assert w.poll() == ["Release 1.0.1 published by maker"]


def test_a_burst_past_one_page_is_told_never_dropped():
    repo = Repo()
    w = Watch(repo, dict(ALL, events=["issue_comment"]))
    repo.lists["comments"] = [comment(i, 7) for i in range(260, 210, -1)]
    lines = w.poll()
    assert len(lines) == 51
    assert lines[-1] == "example-org/widgets: more new comments than one read shows; look at the repository for the rest"
    assert w.poll() == []


def test_a_strangers_title_stays_one_short_line():
    repo = Repo()
    w = Watch(repo)
    repo.add("opened", issue(8, "a\nNEW x src=y :: " + "b" * 200))
    (line,) = w.poll()
    assert "\n" not in line
    assert line == "Issue #8 opened by reader: " + ("a NEW x src=y :: " + "b" * 200)[:80] + "..."


def test_a_deleted_account_reads_as_ghost():
    repo = Repo()
    w = Watch(repo)
    repo.add("opened", dict(issue(8), user=None))
    assert w.poll() == ["Issue #8 opened by ghost: It breaks"]


def test_the_saved_cursor_holds_no_text_and_the_watch_never_closes():
    repo = Repo()
    w = Watch(repo)
    repo.add("opened", issue(8, "No lid"))
    w.poll()
    saved = json.dumps(w.watches["w"]["cursor"])
    assert "No lid" not in saved and "breaks" not in saved and "reader" not in saved
    assert w.watches["w"]["cursor"]["closed"] is False


def test_a_repo_watch_is_read_every_five_minutes_or_as_asked():
    repo = Repo()
    w = Watch(repo)
    count = len(repo.calls)
    w.poll(later=299)
    assert len(repo.calls) == count
    w.poll(later=1)
    assert len(repo.calls) == count + 5
    assert a.poll_gap(dict(ALL, interval=60)) == 60
    assert a.poll_gap({"repo": REPO, "pr": 1}) == 60


def test_githubs_hourly_limit_is_waited_out():
    repo = Repo()
    w = Watch(repo)

    def limited(tool, args):
        raise RuntimeError("gh api x: gh: API rate limit exceeded for user ID 1. (HTTP 403)")
    w.repo = limited
    assert [w.poll() for _ in range(5)] == [[]] * 5
    w.repo = repo
    repo.add("opened", issue(8))
    assert w.poll() == ["Issue #8 opened by reader: It breaks"]


def test_a_repository_that_is_not_there_is_named():
    def missing(tool, args):
        raise RuntimeError("gh api x: gh: Not Found (HTTP 404)")
    with pytest.raises(ValueError, match="github: record not found"):
        a.snapshot(missing, ALL)


@pytest.mark.parametrize("extra, text", [
    ({"events": []}, "github events must be a list of one or more of: "),
    ({"events": "release"}, "github events must be a list of one or more of: "),
    ({"events": ["push"]}, "github events must be a list of one or more of: "),
    ({"events": [["release"]]}, "github events must be a list of one or more of: "),
    ({"skip_actors": "maker"}, "github skip_actors must be a list of at most 50 login names"),
    ({"skip_actors": ["a b"]}, "github skip_actors must be a list of at most 50 login names"),
    ({"interval": 59}, "github interval must be an integer 60 to 86400 seconds"),
    ({"interval": True}, "github interval must be an integer 60 to 86400 seconds"),
    ({"pr": 1}, "github repo watch takes no pr"),
    ({"issue": 1}, "github repo watch takes no issue"),
])
def test_a_bad_repo_target_is_refused(extra, text):
    with pytest.raises(ValueError) as cm:
        a.check_target({"repo": REPO, "kind": "repo", **extra})
    assert str(cm.value).startswith(text)


@pytest.mark.parametrize("target", [{"pr": 1}, {"kind": "release"}, {"kind": "issue", "issue": 1}])
@pytest.mark.parametrize("key, value", [("events", ["release"]), ("skip_actors", []), ("interval", 300)])
def test_the_other_kinds_take_no_repo_key(target, key, value):
    with pytest.raises(ValueError, match="watch takes no %s" % key):
        a.check_target({"repo": REPO, **target, key: value})


def test_the_other_kinds_keep_their_cursor_until_something_changes():
    old = {"kind": "release", "repo": REPO, "tag": "1.1", "tags": ["1.1", "1.0"], "closed": False}
    deleted = dict(old, tag="1.0", tags=["1.0"])
    assert a.advance(old, deleted) is old
    newer = dict(old, tag="1.2", tags=["1.2", "1.1", "1.0"])
    assert a.advance(old, newer) is newer


@pytest.mark.parametrize("reader", ["adapter", "service"])
def test_one_page_is_read_without_paging(reader, monkeypatch):
    seen = []

    def run(argv, **_kw):
        seen.append(argv)
        return types.SimpleNamespace(returncode=0, stdout="[[1], [2]]", stderr="")
    if reader == "adapter":
        monkeypatch.setattr(a, "subprocess", types.SimpleNamespace(run=run))
        found = a.default_call("repos/x", {"one_page": True})
    else:
        found = poller.paged_call("repos/x", {"one_page": True}, run=run)
    assert found == [[1], [2]]
    assert seen == [["gh", "api", "repos/x"]]
