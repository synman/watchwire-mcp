"""GitHub watch adapter. Reads one pull request, one release line or one issue through the gh CLI (no MCP mount)."""
import json
import re
import subprocess

SOURCE = "github"
MOUNT = None
MIN_POLL = 60
KEEP = 50
KINDS = ("pr", "release", "issue")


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
    """Run one `gh api` path, every page of it, and parse its JSON. A non-zero exit raises with the
    stderr text kept."""
    proc = subprocess.run(["gh", "api", "--paginate", "--slurp", tool], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("gh api %s: %s" % (tool, proc.stderr[:200]))
    return _merge(json.loads(proc.stdout))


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
        raise ValueError("github kind must be pr, release or issue")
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


def snapshot(call, target):
    check_target(target)
    kind = target.get("kind", "pr")
    if kind == "release":
        return _release(call, target)
    if kind == "issue":
        return _issue(call, target)
    return _pr(call, target)


def diff(old, new):
    kind = new.get("kind", "pr")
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
