---
name: record-watches
description: Target keys, wake lines and traps for the 13 sources that watch a record someone else changes, such as tickets, approvals, pull requests, topics, mail, pipeline runs, crash issues, guest presence, smoke packs and certificates. Load before watch_add for one and when its wake arrives.
---

# Watching a record

## When to load this skill

- Load it before `watch_add` for one of the sources below.
- Load it when a wake carries one of their lines.
- The watching skill holds the rules for every wake, and how to change or remove a watch.

## Rules for every source

- A source wake line reads "NEW <watch-id> src=<source> :: <line>". The lines below are the `<line>` part.
- The first poll is a silent baseline. A state already true then never wakes you. A record already closed is the exception.
- Read `now` in the `watch_add` answer. The watch is saved with `confirmed` true even when `now` shows an error.
- A closed record sends "CLOSED <watch-id> src=<source> :: record closed; watch ended". `github` words the middle part its own way.
- With `once` true the watch ends on its first wake, whatever that wake says.
- Timeouts, 5xx answers and connection or TLS faults are skipped with no count and no wake, for as long as they last. Silence does not prove the source was read.
- An error that only comes as text is skipped for 502, 503, 504, a timeout and the like. Other errors count.
- 3 counted failures in a row, such as "record not found", send a "STOPPED" line. A rate limit (429) stops the watch at once.
- In wake text, a run of 40 or more id or path characters with letters and digits is masked. At the end of a line, 16 is enough.

## jira

- Target: `key`.
- Lines: "<key> comment by <name> at <time>", "<key> status: <old> → <new>", "<key> assignee: <old> → <new>".
- Summary, description, other fields and comment edits are silent. Your own comments wake you.
- A done-category status closes the watch, at once if it is done already.
- Only the last 50 comments are compared. Past 50, a deleted comment can bring an old one back as new.

## servicenow

- Target: `table`, `sys_id` (32 lower-case hex). Optional `fields`, a list of 1 to 10 field names.
- Line: "<number> <field>: <old> → <new>".
- Without `fields`, only state, priority and assignee wake you. Work notes and other updates are silent.
- With `fields`, only those fields wake you. Name state too if you still want it.
- A misspelt field name is accepted and never wakes. Check the name first.
- It closes when the record's active flag turns false.

## snow_approvals

- Target: none needed. Optional `type`.
- Lines: "approval waiting: <record>", "approval no longer waiting: <record>".
- It reads the approvals of the ServiceNow sign-in the service uses. Do not assume that is you.
- Only direct approvals count, not delegated ones. One read asks for 50 rows at most.
- It never closes.

## github

- Target: `repo` as "owner/name". `kind` is `pr` (default, needs `pr`), `issue` (needs `issue`), `release` or `repo`.
- `pr` lines: "PR #<n> <review state> by <login>", "PR #<n> review comment by <login>", "PR #<n> comment by <login>", "PR #<n> new head <sha>", "PR #<n> check <name>: <old> → <new>".
- A `pr` watch wakes on every check step, so a busy run wakes you often. It closes as "PR #<n> merged" or "PR #<n> closed without merge".
- `issue` wakes on "Issue #<n> comment by <login>" and on close. Labels and edits are silent.
- `release` wakes on "Release <owner/name> <tag> published". Drafts and prereleases are ignored.
- `repo` only: `events`, `skip_actors` (logins) and `interval` (60 to 86400 seconds, default 300).
- `events` takes `issue_opened`, `pr_opened`, `issue_comment`, `pr_review_comment`, `issue_closed`, `pr_closed`, `release`, `prerelease`.
- The default is `issue_opened`, `pr_opened` and `release`. Comments, closes and prereleases must be asked for.
- `repo` lines name the number or tag and the login, such as "PR #<n> opened by <login>: <title>". Too much for one read says "more new ... than one read shows".
- Comment bodies are never in a wake. Your own comments wake you unless `skip_actors` names you on a `repo` watch.

## stash

- Target: `project`, `repo`, `pr`.
- Lines start "PR <project>/<repo>#<n>", then "<action> by <name>", "REPLIED by <name>", "reviewer added: <name> (<status>)", "<name> review: <old> → <new>" or "state: <old> → <new>".
- A removed reviewer is silent. Only the last 50 activities are read.
- MERGED or DECLINED closes it.

## kb

- Target: `topic`, a topic key. It need not exist yet.
- Lines: "KB topic <key> written: <first line>", "KB topic <key> changed: <first line>", "KB topic <key> removed".
- A change to metadata alone is silent. Your own edits wake you.
- A topic that exists at add time is baseline. Read it now if you wait for an answer that may be there.

## mail

- Target: `query` (no double quote). Optional `subject`, a case-insensitive piece of the subject.
- Line: "Mail from <sender> at <time>: <subject>". No body. Read the message before you act.
- It searches the mailbox the service is signed in to, in every folder but drafts. Sent mail that matches wakes you too.
- "Mail search full: over 100 messages since the last read, older ones may be missed" means narrow the `query`.

## aem_pipeline

- Target: `program`, `pipeline`.
- Lines: "pipeline <id> run <run> started (<trigger>), <status>", "pipeline <id> run <run>: <old> → <new>". A failure adds "at step <step>".
- It never closes. With `once` true it ends on the first line, often only a run starting.
- Only the latest run is read. A run that comes and goes between two polls is lost.

## akamai_activation

- Target: `property` (the property id), `network`.
- Lines: "<property> v<version> to <network>: <status> (activation <id>)", "<property> activation <id> v<version> <network>: <old> → <new>".
- Only 10 activations are read. It never closes.

## crashlytics

- Target: `project`, `app`.
- Line: "new top issue on <app>: <title> (<id>)".
- Only an issue id new to the top 20 wakes you. More events on a listed issue are silent.
- A report with no parsed issue is an error. A crash-free app is stopped after 3 failures.
- It polls every 15 minutes at most.

## presence

- Target: `chat_id`, `guest` (the guest's name).
- Lines: "Guest out: <guest> not in <chat_id>, rejoin on the channel key", "Guest back in: <guest> in <chat_id>".
- A guest already out at add time is silent until they join.
- It polls every 5 minutes at most. An absence is confirmed after 30 seconds, so a shorter one is ignored. One between polls is not seen.

## smoke_pack

- Target: `pack`.
- Lines: "pack <name> <old> → <new>, <failed>/<total> failed", "pack <name> failing now: <urls>".
- It reads the pack's status and starts no run of its own.
- Only the first 10 failing urls, sorted, are compared. It polls every 5 minutes at most. It never closes.

## venafi_certificate

- Target: `query` (finds the certificate), `id` (picks it). Optional `warn_days`, a number, default 30.
- Lines: "<name> renewed, valid to <date>", "<name> valid to: <old> → <new>", "<name> expires within <days> days (<date>)", "<name> expired".
- A certificate already near or past expiry at add time is baseline and never says so. Check `now`.
- If `query` stops returning that `id`, the watch is stopped after 3 failures.
- It polls every 15 minutes at most. It never closes.
