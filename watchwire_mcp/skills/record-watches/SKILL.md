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

- A source wake line reads "NEW WATCH-ID src=SOURCE :: LINE". The lines below are the `LINE` part. A word in capitals, such as WATCH-ID or SOURCE, stands for a value.
- The first poll is a silent baseline. A state already true then never wakes you. A record already closed is the exception.
- Read `now` in the `watch_add` answer. The watch is saved with `confirmed` true even when `now` shows an error.
- A closed record sends "CLOSED WATCH-ID src=SOURCE :: record closed; watch ended". `github` words the middle part its own way.
- With `once` true the watch ends on its first wake, whatever that wake says.
- Timeouts, 5xx answers and connection or TLS faults are skipped with no count and no wake, for as long as they last. Silence does not prove the source was read.
- An error that only comes as text is skipped for 502, 503, 504, a timeout and the like. Other errors count.
- A `jira` watch whose sign-in failed is held, not stopped: one "sign-in failed" line, then a try every 15 minutes. Do not add it again.
- 3 counted failures in a row, such as "record not found", send a "STOPPED" line. A rate limit (429) stops the watch at once.
- In wake text, a run of 40 or more id or path characters with letters and digits is masked. At the end of a line, 16 is enough.

## jira

- Target: `key`.
- Lines: "KEY comment by NAME at TIME", "KEY status: BEFORE → AFTER", "KEY assignee: BEFORE → AFTER".
- Summary, description, other fields and comment edits are silent. Your own comments wake you.
- A done-category status closes the watch, at once if it is done already.
- Only the last 50 comments are compared. Past 50, a deleted comment can bring an old one back as new.

## servicenow

- Target: `table`, `sys_id` (32 lower-case hex). Optional `fields`, a list of 1 to 10 field names.
- Line: "NUMBER FIELD: BEFORE → AFTER".
- Without `fields`, only state, priority and assignee wake you. Work notes and other updates are silent.
- With `fields`, only those fields wake you. Name state too if you still want it.
- A misspelt field name is accepted and never wakes. Check the name first.
- It closes when the record's active flag turns false.

## snow_approvals

- Target: none needed. Optional `type`.
- Lines: "approval waiting: RECORD", "approval no longer waiting: RECORD".
- It reads the approvals of the ServiceNow sign-in the service uses. Do not assume that is you.
- Only direct approvals count, not delegated ones. One read asks for 50 rows at most.
- It never closes.

## github

- Target: `repo` as "owner/name". `kind` is `pr` (default, needs `pr`), `issue` (needs `issue`), `release` or `repo`.
- `pr` lines: "PR #N REVIEW-STATE by LOGIN", "PR #N review comment by LOGIN", "PR #N comment by LOGIN", "PR #N new head SHA", "PR #N check NAME: BEFORE → AFTER".
- A `pr` watch wakes on every check step, so a busy run wakes you often. It closes as "PR #N merged" or "PR #N closed without merge".
- `issue` wakes on "Issue #N comment by LOGIN" and on close. Labels and edits are silent.
- `release` wakes on "Release OWNER/NAME TAG published". Drafts and prereleases are ignored.
- `repo` only: `events`, `skip_actors` (logins) and `interval` (60 to 86400 seconds, default 300).
- `events` takes `issue_opened`, `pr_opened`, `issue_comment`, `pr_review_comment`, `issue_closed`, `pr_closed`, `release`, `prerelease`.
- The default is `issue_opened`, `pr_opened` and `release`. Comments, closes and prereleases must be asked for.
- `repo` lines name the number or tag and the login, such as "PR #N opened by LOGIN: TITLE". Too much for one read says "more new ... than one read shows".
- Comment bodies are never in a wake. Your own comments wake you unless `skip_actors` names you on a `repo` watch.

## stash

- Target: `project`, `repo`, `pr`.
- Lines start "PR PROJECT/REPO#N", then "ACTION by NAME", "REPLIED by NAME", "reviewer added: NAME (STATUS)", "NAME review: BEFORE → AFTER" or "state: BEFORE → AFTER".
- A removed reviewer is silent. Only the last 50 activities are read.
- MERGED or DECLINED closes it.

## kb

- Target: `topic`, a topic key. It need not exist yet. Optional `condition` and `quiet_after` drive a
  topic to closure instead of only noticing it changed.
- Lines: "KB topic KEY written: FIRST-LINE", "KB topic KEY changed: FIRST-LINE", "KB topic KEY removed".
  A change to metadata alone is silent; your own edits wake you.
- A topic that exists at add time is baseline. Read it now if you wait for an answer that may be there.
- `condition` names a body predicate this service watches for you:

  ```
  {"pattern": "a regex, 1 to 200 characters, checked at add time", "since": "2027-01-01", "negate": true}
  ```

  Only `pattern` is required. Edge-triggered: it wakes once when the body's truth value flips, never
  again while it holds, searching the whole body, never cut short. The matched text is the pattern's
  first capturing group, or the whole match when it has none. When `since` is given, the truth also
  needs that matched text to be at or after it, in date order. `negate` flips the truth, so a pattern
  that is normally present can wake when it goes away instead, such as the last open checklist box
  closing. Lines: "KB topic KEY now matches its condition", "KB topic KEY no longer matches its
  condition". With `condition` set, an edit alone is silent — only the edge, the quiet line below, or
  a removal wake you. A timed-out or failed search reads as unresolved, never flipped into a match, but
  the last resolved truth is kept for the next edge; 5 unresolved polls in a row wake "KB topic KEY
  condition could not be read for 5 polls in a row" once, again only after one resolves and then fails 5 more.
- `quiet_after` is a whole number of seconds, at least 3600. The first poll where the topic's last
  change is at least that old, and `condition` still reads false (or is absent), wakes "KB topic KEY
  quiet for N seconds with its condition still false" once, then not again until the topic changes —
  one wake per quiet spell, never a repeat, never on the poll the body itself just changed.
- `condition` reads the raw body, code fences and quoted examples included: an open checklist box can
  match one sitting in a quoted example, not a real open item. Narrow the pattern, or check the body.

## mail

- Target: `query` (no double quote). Optional `subject`, a case-insensitive piece of the subject. Optional `mailbox`, an address, where the mail server serves more than one.
- Line: "Mail from SENDER at TIME: SUBJECT". No body. Read the message before you act.
- With no `mailbox` it searches the mail server's own first mailbox. It covers every folder but drafts. Sent mail that matches wakes you too.
- "Mail search full: over 100 messages since the last read, older ones may be missed" means narrow the `query`.

## aem_pipeline

- Target: `program`, `pipeline`.
- Lines: "pipeline ID run RUN started (TRIGGER), STATUS", "pipeline ID run RUN: BEFORE → AFTER". A failure adds "at step STEP".
- It never closes. With `once` true it ends on the first line, often only a run starting.
- Only the latest run is read. A run that comes and goes between two polls is lost.

## akamai_activation

- Target: `property` (the property id), `network`.
- Lines: "PROPERTY vVERSION to NETWORK: STATUS (activation ID)", "PROPERTY activation ID vVERSION NETWORK: BEFORE → AFTER".
- Only 10 activations are read. It never closes.

## crashlytics

- Target: `project`, `app`.
- Line: "new top issue on APP: TITLE (ID)".
- Only an issue id new to the top 20 wakes you. More events on a listed issue are silent.
- A report with no parsed issue is an error. A crash-free app is stopped after 3 failures.
- It polls every 15 minutes at most.

## presence

- Target: `chat_id`, `guest` (the guest's name).
- Lines: "Guest out: GUEST not in CHAT-ID, rejoin on the channel key", "Guest back in: GUEST in CHAT-ID".
- A guest already out at add time is silent until they join.
- It polls every 5 minutes at most. An absence is confirmed after 30 seconds, so a shorter one is ignored. One between polls is not seen.

## smoke_pack

- Target: `pack`.
- Lines: "pack NAME BEFORE → AFTER, FAILED/TOTAL failed", "pack NAME failing now: URLS".
- It reads the pack's status and starts no run of its own.
- Only the first 10 failing urls, sorted, are compared. It polls every 5 minutes at most. It never closes.

## venafi_certificate

- Target: `query` (finds the certificate), `id` (picks it). Optional `warn_days`, a number, default 30.
- Lines: "NAME renewed, valid to DATE", "NAME valid to: BEFORE → AFTER", "NAME expires within DAYS days (DATE)", "NAME expired".
- A certificate already near or past expiry at add time is baseline and never says so. Check `now`.
- If `query` stops returning that `id`, the watch is stopped after 3 failures.
- It polls every 15 minutes at most. It never closes.
