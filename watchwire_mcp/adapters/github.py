"""GitHub watch adapter. Reads one pull request, one release line, one issue or a whole repository
through the gh CLI (no MCP mount)."""
import json
import re
import subprocess

SOURCE = "github"
MOUNT = None
MIN_POLL = 60
KEEP = 50
KINDS = ("pr", "release", "issue", "repo")
# What a repo watch can wake on -> the one list that shows it. Each list is one call per poll.
EVENTS = {"issue_opened": "opened", "pr_opened": "opened", "issue_comment": "comments",
          "pr_review_comment": "review_comments", "issue_closed": "changes", "pr_closed": "changes",
          "release": "releases", "prerelease": "releases"}
DEFAULT_EVENTS = ("issue_opened", "pr_opened", "release")
READS = {"opened": ("issues?state=all&sort=created&direction=desc&per_page=%d", 50),
         "comments": ("issues/comments?sort=created&direction=desc&per_page=%d", 50),
         "review_comments": ("pulls/comments?sort=created&direction=desc&per_page=%d", 50),
         "changes": ("issues/events?per_page=%d", 100),
         "releases": ("releases?per_page=%d", 50)}
REPO_KEYS = ("events", "interval", "skip_actors")
DEFAULT_INTERVAL, MIN_INTERVAL, MAX_INTERVAL = 300, 60, 86400
TITLE_CHARS = 80


def _merge(pages):
    """One result from the pages `gh api --paginate --slurp` gives. One page is that page; list pages
    concatenate; check-run pages merge into one check_runs list; any other multi-page shape keeps
    its first page."""
    if not isinstance(pages, list):
        return pages
    if len(pages) == 1:
        return pages[0]
    if all(isinstance(p, list) for p in pages):
        return [item for page in pages for item in page]
    if all(isinstance(p, dict) and isinstance(p.get("check_runs"), list) for p in pages):
        return {"check_runs": [run for p in pages for run in p["check_runs"]]}
    return pages[0]


def default_call(tool, args):
    """Run one `gh api` path and parse its JSON: every page, or only the first with one_page in args.
    A non-zero exit raises with the stderr text kept."""
    pages = [] if args.get("one_page") else ["--paginate", "--slurp"]
    proc = subprocess.run(["gh", "api", *pages, tool], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("gh api %s: %s" % (tool, proc.stderr[:200]))
    found = json.loads(proc.stdout)
    return _merge(found) if pages else found


def _last(items):
    return dict(list(items.items())[-KEEP:])


def check_target(target):
    """Refuse a target whose kind, number keys or numbers do not fit that kind."""
    if "repo" not in target:
        raise ValueError("github repo must be owner/name")
    repo = target["repo"]
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) \
            or any(part in (".", "..") for part in repo.split("/")):
        raise ValueError("github repo must be owner/name")
    if "pr" in target and not re.fullmatch(r"[0-9]+", str(target["pr"])):
        raise ValueError("github pr must be a number")
    if "kind" in target and target["kind"] not in KINDS:
        raise ValueError("github kind must be pr, release, issue or repo")
    kind = target.get("kind", "pr")
    if kind == "pr" and "pr" not in target:
        raise ValueError("github pr watch needs pr")
    if kind == "issue" and "issue" not in target:
        raise ValueError("github issue watch needs issue")
    if "issue" in target and not re.fullmatch(r"[0-9]+", str(target["issue"])):
        raise ValueError("github issue must be a number")
    own = kind if kind in ("pr", "issue") else None
    for key in ("pr", "issue"):
        if key in target and key != own:
            raise ValueError("github %s watch takes no %s" % (kind, key))
    if kind == "repo":
        _check_repo(target)
        return
    for key in REPO_KEYS:
        if key in target:
            raise ValueError("github %s watch takes no %s" % (kind, key))


def _check_repo(target):
    events = target.get("events", list(DEFAULT_EVENTS))
    if not isinstance(events, list) or not events or not all(isinstance(e, str) and e in EVENTS for e in events):
        raise ValueError("github events must be a list of one or more of: %s" % ", ".join(EVENTS))
    actors = target.get("skip_actors", [])
    if not isinstance(actors, list) or len(actors) > 50 or not all(
            isinstance(a, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}(\[bot\])?", a) for a in actors):
        raise ValueError("github skip_actors must be a list of at most 50 login names")
    interval = target.get("interval", DEFAULT_INTERVAL)
    if isinstance(interval, bool) or not isinstance(interval, int) or not MIN_INTERVAL <= interval <= MAX_INTERVAL:
        raise ValueError("github interval must be an integer %d to %d seconds" % (MIN_INTERVAL, MAX_INTERVAL))


def poll_gap(target):
    """Seconds between polls of this target. A repo watch makes up to five calls, so it is read less often."""
    return target.get("interval", DEFAULT_INTERVAL) if target.get("kind") == "repo" else MIN_POLL


def _get(call, path, target):
    """One read of a record; a 404 means the record does not exist."""
    try:
        return call(path, {})
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            raise ValueError("github: record not found: %s" % (target,)) from e
        raise


def _release(call, target):
    repo = target["repo"]
    releases = _get(call, "repos/%s/releases?per_page=100" % repo, target)
    stable = [r["tag_name"] for r in releases if not r["draft"] and not r["prerelease"]]
    return {"kind": "release", "repo": repo, "tag": stable[0] if stable else None,
            "tags": stable[:50], "closed": False}


def _issue(call, target):
    repo, issue = target["repo"], target.get("issue")
    base = "repos/%s" % repo
    record = _get(call, "%s/issues/%s?per_page=100" % (base, issue), target)
    comments = call("%s/issues/%s/comments?per_page=100" % (base, issue), {})
    return {
        "kind": "issue",
        "issue": issue,
        "state": record["state"],
        "comments": _last({str(c["id"]): "comment by %s" % c["user"]["login"] for c in comments}),
        "closed": record["state"] == "closed",
    }


def _pr(call, target):
    repo, pr = target["repo"], target.get("pr")
    base = "repos/%s" % repo
    p = _get(call, "%s/pulls/%s?per_page=100" % (base, pr), target)
    head = p["head"]["sha"]
    reviews = call("%s/pulls/%s/reviews?per_page=100" % (base, pr), {})
    comments = call("%s/pulls/%s/comments?per_page=100" % (base, pr), {})
    issue = call("%s/issues/%s/comments?per_page=100" % (base, pr), {})
    runs = call("%s/commits/%s/check-runs?per_page=100" % (base, head), {})["check_runs"]
    return {
        "pr": pr,
        "state": p["state"],
        "merged": bool(p["merged"]),
        "head": head,
        "reviews": _last({str(r["id"]): "%s by %s" % (r["state"], r["user"]["login"]) for r in reviews}),
        "comments": _last({str(c["id"]): "review comment by %s" % c["user"]["login"] for c in comments}),
        "issue_comments": _last({str(c["id"]): "comment by %s" % c["user"]["login"] for c in issue}),
        "checks": {r["name"]: r["conclusion"] or r["status"] for r in runs},
        "closed": p["state"] == "closed",
    }


def _login(record):
    return (record or {}).get("login") or "ghost"


def _title(record):
    text = " ".join(str(record.get("title") or "").split())
    return text if len(text) <= TITLE_CHARS else text[:TITLE_CHARS] + "..."


def _rows(read, items):
    """(key, order, event, actor, line) of each item in one list. event is None for an item no event names."""
    for item in items:
        if read == "opened":
            is_pr, who = "pull_request" in item, _login(item.get("user"))
            yield (str(item["number"]), item["number"], "pr_opened" if is_pr else "issue_opened", who,
                   "%s #%s opened by %s: %s" % ("PR" if is_pr else "Issue", item["number"], who, _title(item)))
        elif read in ("comments", "review_comments"):
            review, who = read == "review_comments", _login(item.get("user"))
            number = item["pull_request_url" if review else "issue_url"].rsplit("/", 1)[-1]
            yield (str(item["id"]), item["id"], "pr_review_comment" if review else "issue_comment", who,
                   "%s #%s by %s" % ("Review comment on PR" if review else "Comment on", number, who))
        elif read == "changes":
            issue, who = item.get("issue"), _login(item.get("actor"))
            if item.get("event") != "closed" or not issue:
                yield str(item["id"]), item["id"], None, who, None
                continue
            pull = issue.get("pull_request")
            how = "closed" if pull is None else "merged" if pull.get("merged_at") else "closed without merge"
            yield (str(item["id"]), item["id"], "issue_closed" if pull is None else "pr_closed", who,
                   "%s #%s %s by %s: %s" % ("Issue" if pull is None else "PR", issue["number"], how, who, _title(issue)))
        elif not item["draft"]:
            pre, who = item["prerelease"], _login(item.get("author"))
            yield ("%s:%s" % (item["id"], "pre" if pre else "stable"), item["published_at"] or "",
                   "prerelease" if pre else "release", who,
                   "%s %s published by %s" % ("Prerelease" if pre else "Release", item["tag_name"], who))


def _repo(call, target):
    """The newest page of each list the events need: {read: {mark, full, seen: {key: [order, line or None]}}}.
    A line is None when the watch does not ask for that event or skips that actor."""
    wanted = target.get("events", DEFAULT_EVENTS)
    skipped = {actor.lower() for actor in target.get("skip_actors", ())}
    lists = {}
    for read in dict.fromkeys(EVENTS[event] for event in wanted):
        path, limit = READS[read]
        items = _get(lambda p, _a: call(p, {"one_page": True}), "repos/%s/%s" % (target["repo"], path % limit), target)
        seen = {key: [order, line if event in wanted and who.lower() not in skipped else None]
                for key, order, event, who, line in _rows(read, items)}
        lists[read] = {"mark": max((order for order, _ in seen.values()), default=None),
                       "full": len(items) >= limit, "seen": seen}
    return {"kind": "repo", "repo": target["repo"], "lists": lists, "closed": False}


def _new_rows(old, new):
    """The rows of one list that were not there before, oldest first. An unseen row older than the newest
    one already read is an old record a deletion moved back onto the page, so it is not new. The exception
    is a prerelease made stable, which keeps its age."""
    found = [(order, line) for key, (order, line) in new["seen"].items() if key not in old["seen"]
             and (old["mark"] is None or order >= old["mark"] or key.replace(":stable", ":pre") in old["seen"])]
    return [line for _order, line in sorted(found, key=lambda row: row[0]) if line]


def _repo_diff(old, new):
    out = []
    for read, page in new["lists"].items():
        before = old["lists"].get(read)
        if before is None:
            continue
        out += _new_rows(before, page)
        if page["full"] and before["seen"] and not set(before["seen"]) & set(page["seen"]):
            out.append("%s: more new %s than one read shows; look at the repository for the rest"
                       % (new["repo"], read.replace("_", " ")))
    return out


def advance(old, new):
    """The cursor to keep. A repo watch keeps every key it has read, without the lines, and never lets
    the mark go back. The other kinds move only when something changed."""
    if new.get("kind") != "repo":
        return new if new["closed"] or diff(old, new) else old
    lists = {}
    for read, page in new["lists"].items():
        marks = [m for m in (page["mark"], old["lists"].get(read, {}).get("mark")) if m is not None]
        lists[read] = {"mark": max(marks, default=None), "full": page["full"],
                       "seen": {key: [order, None] for key, (order, _line) in page["seen"].items()}}
    return dict(new, lists=lists)


def snapshot(call, target):
    check_target(target)
    kind = target.get("kind", "pr")
    if kind == "repo":
        return _repo(call, target)
    if kind == "release":
        return _release(call, target)
    if kind == "issue":
        return _issue(call, target)
    return _pr(call, target)


def diff(old, new):
    kind = new.get("kind", "pr")
    if kind == "repo":
        return _repo_diff(old, new)
    if kind == "release":
        if new["tag"] is not None and new["tag"] != old["tag"] and new["tag"] not in old.get("tags", []):
            return ["Release %s %s published" % (new["repo"], new["tag"])]
        return []
    if kind == "issue":
        return ["Issue #%s %s" % (new["issue"], text) for k, text in new["comments"].items()
                if k not in old["comments"]]
    tag = "PR #%s" % new["pr"]
    out = []
    for key in ("reviews", "comments", "issue_comments"):
        out += ["%s %s" % (tag, text) for k, text in new[key].items() if k not in old[key]]
    if new["head"] != old["head"]:
        out.append("%s new head %s" % (tag, new["head"][:7]))
    for name, val in new["checks"].items():
        if old["checks"].get(name) != val:
            out.append("%s check %s: %s → %s" % (tag, name, old["checks"].get(name), val))
    return out


def closed_note(snap):
    """What the engine's one CLOSED line says, so a merge or close is one line, not three."""
    if snap.get("kind") == "issue":
        return "Issue #%s closed" % snap["issue"]
    return "PR #%s %s" % (snap["pr"], "merged" if snap["merged"] else "closed without merge")
