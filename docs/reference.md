# watchwire-mcp reference

Every tool, source, check kind and setting, in one place. For how the parts fit, read [architecture.md](architecture.md). For day to day running, read [operators-guide.md](operators-guide.md).

## Tools

- `watch_sources` (read): says how to choose, lists the sources a watch can poll, and what each one that is not available here still needs.
- `watch_list` (read): lists one owner's watches, with each watch's end time and saved instructions.
- `watch_events` (read): lists recent watch events.
- `watch_now` (read): shows what one watch sees right now, without moving its place. The same answer comes back for 60 seconds, so it is no poller.
- `watch_add` (write, requires `confirmed=True`): adds a watch and shows what its source reads now. Omit `watch_id` to have one made. `once` true ends the watch after its first wake. Optional `instructions`, at most 4000 characters, tell the woken agent how to handle what comes in. Optional `days` ends the watch; without it the watch never ends, except a `timer`, which ends after 30 days.
- `watch_edit` (write, requires `confirmed=True`): changes `instructions`, `days` or `once` on a live watch, which keeps its place. An empty `instructions` removes the text, and `days` 0 means no end.
- `watch_tick` (write, requires `confirmed=True`): answers a `timer` tick. Optional `next_in` moves the next tick, `reason` says why in at most 200 characters, and `quiet` marks a tick that changed nothing.
- `watch_remove` (write, requires `confirmed=True`): removes a watch and its stored events.
- `watch_report` (write, requires `confirmed=True`): stores a node's process report, replacing the node's previous one. `node` is one of `WATCHWIRE_HOSTS`; `report` is an object of process name to `true` (up) or `false` (down), at most 128 entries, each name matching `[A-Za-z0-9._:-]{1,64}`, each value a real boolean. A bad entry is refused and names the first bad process.

The `process` watch source reads the stored report. Its target keys: `node` (one of `WATCHWIRE_HOSTS`), `checks` (a non-empty list of at most 128 check objects, required), and `stale_after` (seconds, optional, default 300). Each check has a `name` matching `[A-Za-z0-9._:-]{1,64}`, a `kind`, and that kind's fields, with unique names:

- `tmux_session` (`session`): true when `tmux has-session -t <session>` exits 0; a `tmux` that cannot run or gives no answer within 10 s leaves the check unread
- `process` (`match`): true when a process command line contains the substring `match`; a process table that `ps` does not give within 10 s leaves the check unread
- `heartbeat_file` (`path`, `max_age`): true when the file was modified at most `max_age` seconds ago, a finite number above 0; `path` must start with `~/` and have no `..` segment
- `log_match` (`path`, `regex`): true when the last 64 KiB of the file match `regex`; `path` must start with `~/` and have no `..` segment, and `regex` must compile and be at most 256 characters with no backreference and no repeat nested in a repeat (the pattern is never echoed on refusal); each owner regex search runs in a child process killed after 2 s, and a timed-out search reads as no match
- `changed` (`path`): true while the files matched by the glob `path` are unchanged since the pusher's baseline; `path` may hold glob characters, at most 2 of its `/` parts may hold a glob character, and `**` is refused; it must start with `~/` and have no `..` segment
- `probe` (`probe`): true when the command the pusher config's `probes` map names exits 0; `probe` must match `[A-Za-z0-9._:-]{1,64}`, and a name the map does not hold is false. Exit 2 means the probe could not read its state and leaves the check unread, as does a command that cannot run or is killed at 10 s. Exit 3 means the probe chose not to judge: the check keeps its last value for as long as that lasts, and the cycle is not counted as unread. Any other exit is false. A Linux host can name `pusher/probes/host_probes.py` in that map, with the subcommands `uptime-over`, `last-boot-clean`, `kernel-log-absent`, `file-match-count-at-most`, `no-failed-units`, `containers-healthy`, `containers-running-at-least`, `no-failed-user-units-matching`, `user-units-active`, `glob-count-at-least`, `http-status`, `ingress-status` and `process-not-stuck`. A node that rotates Claude accounts with claude-swap can name `pusher/probes/account_probes.py`, with the subcommands `on-account`, `ready`, `return-on-time`, `capacity`, `healthy` and `will-last`

- `json_above` (`path`, `key`, `value`, optional `where`): true when the number at `key` is above `value` in the newest usable file the glob `path` matches. A usable file's last line is a JSON object that holds a number at `key` and equals every pair in `where`, so a run still going is passed over; only the 20 newest files are read. `path` follows the `changed` rules, and may also be `~/.claude/test-timings/<suite>/run-*.jsonl`
- `json_value` (`path`, `select`, `op`, optional `value`): true while one value picked from the JSON file at `path` meets `op`. The whole file is one JSON document of at most 1 MiB, so a pretty-printed file works. `path` starts with `~/`, has no `..` segment and no glob character, and is not a protected location. `select` is dot-separated keys with `[n]` list indexes, such as `accounts[1].usage.pct`, at most 120 characters, and may not use `[*]`. `op` is `above` or `below` (`value` a finite number), `equals` or `differs` (`value` a string of 1 to 200 characters, a number or a bool), or `present` or `absent` (no `value`). A file that is missing, unreadable, too big or not JSON reads false for every `op`. A value that is missing or `null` reads false, except for `absent`, which reads true. `above` and `below` are false for a value that is not a number; `equals` and `differs` are false for a list or an object (proof: `watchwire_mcp/checks.py` `_validate_json_value`; `pusher/watch_push.py` `json_value`; `tests/test_json_value.py`)

The watch carries its checks, so the service keeps no other list of them. Two process watches on one node may share a check name only with an equal definition; `watch_add` refuses a name defined differently. The watch wakes its owner when a `tmux_session`, `process`, `heartbeat_file` or `probe` check goes down or comes back up, when a `log_match`, `json_above` or `json_value` check goes from false to true, when a `changed` check goes from true to false, and when the node's report is missing or older than `stale_after`. A check name absent from a fresh report is pending and wakes nobody. A confirmed `watch_report` answers with `checks`, the node's active process check list, which is what the pusher runs.

An instance lists and accepts only the sources it can serve: `process` and `timer` always, `http_probe` when `WATCHWIRE_PROBE_HOSTS` is set, `github` when `gh` has a token, `azure` when `az` is installed (on `PATH`, or the file `WATCHWIRE_AZ_BIN` names), `mcp` when `WATCHWIRE_MCP_SERVERS` names a server with an address, and the other 13 when the server they read through has an address and, at `watch_add`, their mount answers within 5 s.


Every call needs the admin bearer. A tool call without it gets HTTP 403 with no `WWW-Authenticate` header (proof: `tests/test_server.py::test_socket_refuses_tokenless_and_serves_bearer`).

A request with no valid bearer may send at most 1 MiB, and its body must be whole within 30 seconds. Past the size it gets HTTP 413, and a stated length over the limit is refused at once. On `/mcp`, a request over the size whose bearer did not verify gets 403 instead, because a client reads its token again on a 403 only. A 403 repeats the call's `id` only when it is a string or an integer, else `null`. All such bodies together may hold at most 8 MiB at one moment, over every connection, and a request past that gets HTTP 503 with `Retry-After: 5`. Past the time it gets HTTP 408. On any other path or method a request with no valid bearer is under the same three bounds and gets the same three answers, 413, 503 and 408, from this layer and not from the path's own handler. That covers `/whisper/deliver`, whose relay bearer is not the admin bearer. The reply is bounded too, so a caller that never reads cannot hold its share of the 8 MiB: on `/mcp` the reply must be fully sent within 30 seconds of the body being whole, and on any other path the body and the reply together get 60 seconds. Past that the request is cut off and its share is given back. A cut before any reply started gets HTTP 504, and a reply already started is dropped (proof: `tests/test_gate_body.py`; the values are `TOKENLESS_MAX_BODY`, `TOKENLESS_MAX_HELD`, `TOKENLESS_BODY_SECONDS` and `TOKENLESS_REPLY_SECONDS` in `watchwire_mcp/server.py`).

Any answer, with or without a bearer, that is ready before the whole request body has arrived waits for the rest first: up to 8 MiB and 2 seconds, read and dropped. Closing with bytes still to come would reset the connection and lose the answer. If some of the body is still unread then, the connection is closed (proof: `tests/test_early_answer.py`; the values are `DROPPED_MAX_BODY` and `DROPPED_BODY_SECONDS`).

## Served skills

On mcp 2.x with `pyyaml` installed, the server serves each folder under `watchwire_mcp/skills/` as a skill. A skill is a short procedure an agent loads before it acts; each is one `SKILL.md` of at most 150 lines. The server instructions name all four, and the `target` description of `watch_add` names the one for six sources: `process`, `chat`, `timer`, `mcp`, `azure` and `github`. On mcp 1.x no skill is served, and the instructions say so (proof: `tests/test_skill.py`, which finds the folders on disk, reads each skill back from a running server and checks every name a skill quotes against the code).

| Skill | Load it for |
|---|---|
| `watching` | choosing a source, a `process`, `chat` or `timer` watch, changing a watch, and the rules for every wake |
| `predicate-watches` | an `mcp`, `azure` or `http_probe` watch: a read on a schedule and a predicate over the answer |
| `record-watches` | the other 13 sources: each one's target keys, wake lines and traps |
| `claude-accounts` | a node that rotates Claude accounts with claude-swap: the [account probes](operators-guide.md#account-probes) and what each wake means |

A client that cannot load a skill reads it as the resource `skill://<name>/SKILL.md`. A new skill is a new folder with a `SKILL.md`; name it in `SKILL_FALLBACK` in `watchwire_mcp/server.py`, which the suite checks against the folders.

## Sources

The 19 watch sources and their target keys (`watch_sources` returns the same list):

- `aem_pipeline`: `program`, `pipeline`
- `akamai_activation`: `property`, `network`
- `azure`: `check` (a name), `az` (1 to 5 `az` argument lists, without the leading `az`), `predicate` (`{"kind": ...}` with `appears`, `disappears` or `changes`, `above` / `below` with a number `value`, or `expr` with a `when` expression over the answers, such as `a * 100 / b > 80`), and optional `interval` (seconds between runs, 300 to 86400, default 3600). Only read-only commands are accepted: a last word of `list`, `show` or `get` (or one starting `list-`, `show-`, `get-`), `graph query`, or `rest --method get` to `https://management.azure.com`. A command that could return a credential is refused. See [Azure watches](operators-guide.md#azure-watches).
- `chat`: `id`, and optional `match`, `text_chars`, `max_messages`, `include_system`, `flags`, `operator_ids`, `poll_seconds`, `agent_posts`, `skip_openings`. `watch_add` refuses a value the poller cannot run: `text_chars` must be an integer 1 to 4000, `max_messages` 1 to 200, `poll_seconds` 15 to 86400, and `include_system` and `agent_posts` true or false, and `skip_openings` a list of up to 20 non-blank strings of at most 64 characters. See [Chat watches](operators-guide.md#chat-watches). `match` and each flag's `sender` and `text` must compile and pass the same complexity check as `http_probe`. Each chat regex search runs in a child process killed after 2 s, and a timed-out search reads as no match (`watch.py` `check_target`, `_search`)
- `crashlytics`: `project`, `app`
- `github`: `repo`, then either `pr` (a pull request, the default), or `kind: "release"` (wakes on a new stable release), or `kind: "issue"` with `issue` (wakes on each new comment; closes when the issue closes), or `kind: "repo"` with optional `events`, `skip_actors` and `interval` (wakes on new issues, pull requests, comments, closes and releases anywhere in the repository; see [Repository watches](operators-guide.md#repository-watches))
- `http_probe`: `url`, `when`, and one of `json_path` or `pattern`; optional `auth` (`"basic"` only) and `interval` (whole seconds between polls, 60 to 86400, default 60). It GETs the url each poll, reads one value from the answer, and tests `when` (`op` one of `eq`, `ne`, `lt`, `gt`, `matches`; `value`). It wakes only when the predicate turns true or false, or when the url becomes unreachable or reachable again. A changed value that leaves the predicate as it was does not wake. Its host must be listed in `WATCHWIRE_PROBE_HOSTS`; a `pattern` or `matches` value is refused over 256 characters, with a backreference, or with a repeat nested in a repeat; each owner regex search runs in a child process killed after 2 s, and a timed-out search reads as no match
- `jira`: `key`
- `kb`: `topic` (a knowledge topic key, which need not exist yet). It wakes each time the topic's text is written, edited or removed, whoever did it, your own edits included. The wake names the topic and its first line. See [Knowledge topic watches](operators-guide.md#knowledge-topic-watches).
- `mail`: `query` (a mailbox search, as Outlook search takes it, such as `subject:nightly report`), and optional `subject` (plain text the subject must hold, any case) and `mailbox` (one mail address, where the mail server serves more than one; without it the server's own first mailbox is read). It wakes on each new message the search finds in any folder of that mailbox. The wake names the sender, the subject and the time, never the body. See [Mail watches](operators-guide.md#mail-watches).
- `mcp`: `server` (a mount named in `WATCHWIRE_MCP_SERVERS`, such as `metrics-mcp`), `tool`, `predicate` (the same kinds as `azure`; an `expr` has one name, `a`, for the picked answer), and optional `arguments` (a JSON object, at most 4000 characters, with no key that names a credential), `select` (a path such as `rows[*].status_set[*]`), `starts_with` (keep only picked values whose text starts with one of these) and `interval` (300 to 86400 seconds, default 3600). Before every call the server's own tool list must mark the tool `readOnlyHint` true, so a watch never runs a tool that writes. See [MCP tool watches](operators-guide.md#mcp-tool-watches).
- `presence`: `chat_id`, `guest`. It wakes the owner when the guest is not in the meeting chat and again when it is back. It polls every 300 s and reads once more after 30 s before it reports a loss, so a guest out for under 30 s is never reported. A watch added while the guest is out arms silently.
- `process`: `node`, `checks`, and optional `stale_after`
- `servicenow`: `table` (a table name) and `sys_id` (32 lower-case hex characters, so no encoded query reaches `table_query`); optional `fields`, a list of up to 10 field names. With `fields`, the watch wakes only when one of them changes
- `smoke_pack`: `pack`
- `snow_approvals`: optional `type`
- `stash`: `project`, `repo`, `pr`. It wakes on a new activity row, a reply inside a comment thread, a reviewer added, a review status change and a state change (proof: `tests/test_adapter_stash.py`). A reply under a comment older than the newest 50 activity rows is not seen.
- `timer`: one or more of `every` (a repeat), `after` (one delay) and `at` (a clock time with its offset, such as `2026-01-31T09:00-05:00`), and optional `reset_by` (1 to 10 ids of your other watches) and `hold_unanswered` (true or false, needs `every`). `after` and `at` do not go together. A length is a whole number and `s`, `m`, `h` or `d`, at most 366 days. Under a minute becomes 60 s and the answer says so. See [Timers](operators-guide.md#timers).
- `venafi_certificate`: `query`, `id`, and optional `warn_days`

### What each source needs on the service host

A source reads through an MCP server, through a command line tool, or by itself. An MCP server is found by the name below, at `WATCHWIRE_MCP_BASE` or at its own address in `WATCHWIRE_MCP_URLS`. You need only the ones you want to watch (proof: each adapter's `MOUNT` in `watchwire_mcp/adapters/`, and `MOUNT_OVERRIDES` in `watchwire_mcp/availability.py`).

| Source | Reads through |
|---|---|
| `process` | the pusher's reports, nothing else |
| `timer` | the service clock, nothing else |
| `http_probe` | its own HTTP client, once `WATCHWIRE_PROBE_HOSTS` is set |
| `github` | the `gh` command, signed in |
| `azure` | the `az` command, signed in |
| `mcp` | any server named in `WATCHWIRE_MCP_SERVERS` |
| `chat` | `az-teams-mcp` |
| `mail` | `az-teams-mcp`, or the server `WATCHWIRE_MAIL_MCP` names. It polls every 300 s |
| `presence` | `az-meetings-mcp` |
| `jira`, `stash` | `atlassian-mcp` |
| `servicenow`, `snow_approvals` | `snow-mcp` |
| `kb` | `kb-mcp` |
| `aem_pipeline` | `aem-cloud-mcp` |
| `akamai_activation` | `akamai-mcp` |
| `crashlytics` | `firebase-mcp` |
| `smoke_pack` | `smoke-mcp` |
| `venafi_certificate` | `venafi-mcp` |

Everything else watchwire depends on is listed in the [README](../README.md#dependencies). These servers are not part of this repository. Each adapter calls named tools and reads named fields, so a different server for the same product fits only if it answers the same way. For any other server, use the `mcp` source: it takes the tool name and the field to read from the watch itself.

## Pusher

Config keys (`pusher/pusher.example.json` is the template; keys starting with `_` are ignored; a `checks` key is refused):

- `node`: the node name, a string
- `url`: the service URL
- `interval`: seconds between cycles (default 60). Until the first push of a run lands, the pusher retries every 10 seconds instead
- `check_cache`: optional path, in a folder of its own. The pusher keeps that folder closed to other users (mode 700): it makes it that way, and closes one that is already there unless it is the home folder or another user's. Closing removes the group and other permissions and keeps the setgid and sticky bits. A path with no folder part leaves the current folder as it is. The list is written to a new mode 600 file and renamed over the cache, so a link at the cache path is replaced and never followed (proof: `tests/test_pusher.py::test_closing_a_cache_folder_keeps_its_special_bits`, `test_a_cache_path_with_no_folder_leaves_the_current_folder_alone`, `test_the_check_cache_is_written_without_following_a_link`). Each successful push saves the service's check list there, and a restart runs that list from its first cycle instead of pushing an empty report
- `bad_checks`: failed checks in a row before a name is reported false (default 2); a `log_match`, `json_above` or `json_value` is reported as read, never debounced
- `unread_checks`: cycles in a row a check may stay unread before it is reported false (default 5). Once false that way it stays false until a read passes. A `tmux_session`, `process` or `probe` check is unread when its state could not be read: `tmux` or `ps` gave no answer within 10 s or could not run, or the probe could not run, was killed at 10 s or exited 2. An unread check keeps its last reported value and never counts toward `bad_checks`. A probe that exits 3 is held the same way and is not counted here

The check list comes from the service. Each push answers with `checks` in the `watch_report` answer: the union of this node's active `process` watches, sorted by name. The pusher runs that list on the next cycle, so a new check runs up to two intervals after the `watch_add`: one push to learn the name, one cycle to run it. A name that the pusher cannot run is reported false at once. The push also carries `unread`, the names that are false only because the pusher could not read or run them: the service then says the check could not be read, not that it is down. A service older than 0.5.10 ignores it. The service holds the list; there is no list to keep in the pusher config.

Check kinds, as the service defines them (`watchwire_mcp/checks.py`); a name matches `[A-Za-z0-9._:-]{1,64}`:

- `tmux_session` (`session`): true when `tmux has-session -t <session>` exits 0; unread when `tmux` cannot run or gives no answer within 10 s
- `process` (`match`): true when a process command line contains the substring `match`, excluding the pusher itself; unread when `ps` fails or gives no answer within 10 s
- `heartbeat_file` (`path`, `max_age`): true when the file exists and was modified at most `max_age` seconds ago; `~` is expanded
- `log_match` (`path`, `regex`): true when the last 64 KiB of the file match `regex`; a missing file or a regex that fails at run time is false
- `changed` (`path`): true while the glob `path` matches the baseline taken on the check's first run, or on the first run after a path change or a pusher restart; `~` is expanded; at most 2 of its `/` parts may hold a glob character, and `**` is refused
- `probe` (`probe`): true when the command the pusher config's `probes` map names exits 0 within 10 s; a name missing from the map is false; exit 2, a kill at 10 s or a command that cannot run is unread, exit 3 is held at its last value with no limit, and any other exit is false
- `json_above` (`path`, `key`, `value`, optional `where`): true when the newest usable file's last JSON line holds a number at `key` above `value`; no usable file is false
- `json_value` (`path`, `select`, `op`, optional `value`): true while the one value `select` picks from the JSON file meets `op`; a file it cannot read is false

The pusher sends the bearer from `WATCHWIRE_ADMIN_TOKEN` in its environment when that is set and non-blank, and otherwise from the vault entry named by the vault `default_entry` setting (read in process by `mcpcall.py`). That entry must hold the `mcp-admin-token` value, or the service refuses every push. Set it to the name of the entry that holds the token.

A `launchd` agent starts with a minimal `PATH`, so the plist sets one that holds `tmux`; without it every `tmux_session` check reads false.

Dry run, which prints `name true`, `name false`, `name unread` or `name held` per check from a checks file in the shape the service returns, and makes no network call:

```bash
python3 pusher/watch_push.py --config pusher/pusher.example.json --once --dry-run --checks pusher/checks.example.json
```

## Settings

Every setting is an environment variable. "Fed by the deploy" means you supply the value yourself, in the environment or as a file `/run/secrets/<setting>`; `deploy/deploy.sh` never handles a secret.

| Key | Purpose | Default |
|-----|---------|---------|
| `WATCHWIRE_DB` | SQLite database path | `~/.watchwire-mcp/watchwire.db` |
| `WATCHWIRE_PORT` | HTTP listen port | `8791` |
| `WATCHWIRE_PUBLIC_HOST` | Hostname the ingress serves the service at (no scheme, port or path). Feeds the allowed Host headers and `NO_PROXY`; the deploy unit sets it from `WATCHWIRE_DEPLOY_PUBLIC_HOST` | unset |
| `WATCHWIRE_ALLOWED_HOSTS` | Comma-separated allowed Host headers | `WATCHWIRE_PUBLIC_HOST` if set, `127.0.0.1:<port>`, `localhost:<port>` |
| `WATCHWIRE_MCP_BASE` | Base URL of the MCP mounts the service calls (`<base>/<mount>`) | `https://` plus `WATCHWIRE_PUBLIC_HOST` |
| `WATCHWIRE_MCP_URL` | URL used by `Client()` when no url is passed, such as `python3 -m watchwire_mcp.mcpcall` | unset (`Client()` raises until set) |
| `WATCHWIRE_EXAMPLE` | Path of a JSON file whose chat options win over the stored ones, read by `watchwire_mcp/watch.py` `options` | unset |
| `WATCHWIRE_DEPLOY_PUBLIC_HOST` | Deploy only: the hostname the unit gets as `WATCHWIRE_PUBLIC_HOST`. Required | none |
| `WATCHWIRE_DEPLOY_MCP_SERVERS` | Deploy only: the comma list the unit gets as `WATCHWIRE_MCP_SERVERS` | empty |
| `WATCHWIRE_DEPLOY_PROBE_HOSTS` | Deploy only: the comma list the unit gets as `WATCHWIRE_PROBE_HOSTS` | empty |
| `WATCHWIRE_DEPLOY_MCP_URLS` | Deploy only: the `name=url` list the unit gets as `WATCHWIRE_MCP_URLS` | empty |
| `WATCHWIRE_DEPLOY_HOSTS`, `WATCHWIRE_DEPLOY_SENDER`, `WATCHWIRE_DEPLOY_OWNER` | Deploy only: what the unit gets as `WATCHWIRE_HOSTS`, `WATCHWIRE_SENDER` and `WATCHWIRE_OWNER`. Required | none |
| `WATCHWIRE_WHISPER_SERVICES` | The isaac `node_whisper` services directory, used only when `WATCHWIRE_AGENT_URL` is unset | `<WATCHWIRE_ISAAC_ROOT>/routing/node-whisper-mcp/services` |
| `WATCHWIRE_HOSTS` | Comma-separated node names the service serves (owners, process nodes, `watch_report`). Empty items are dropped; the service refuses to start without one | none: required |
| `WATCHWIRE_SENDER` | Sender address on each wake whisper | none: required |
| `WATCHWIRE_ISAAC_ROOT` | isaac checkout the service reads its vault and whisper libraries from. Not needed when `WATCHWIRE_ADMIN_TOKEN` and `WATCHWIRE_AGENT_URL` are set | `~/ai/claude-isaac` |
| `WATCHWIRE_BIND` | Address uvicorn listens on | `127.0.0.1` |
| `WATCHWIRE_ADMIN_TOKEN` | Admin bearer token used instead of the vault entry `mcp-admin-token`. Use it for a container, or on a host with no vault. The pusher reads it too, before the vault. Read once at start, then removed from the environment, so no subprocess inherits it. At start the service reads `WATCHWIRE_ADMIN_TOKEN`, `WATCHWIRE_RELAY_BEARER`, `WATCHWIRE_PROBE_BASIC_AUTH` and `GH_TOKEN` from files of those names under `/run/secrets` when the environment does not set them | unset (read from the vault) |
| `WATCHWIRE_LOG_LEVEL` | Start level of the server's own log lines, on stderr: one of `DEBUG`, `INFO` or `WARNING`. `ERROR`, `CRITICAL` and any other name stop the server at start with `ValueError: WATCHWIRE_LOG_LEVEL names an unknown logging level: 'ERROR'`, naming the value. A tool's failure is logged with its exception type only, never its message or traceback. At `DEBUG` the MCP SDK and its stream library stay at `WARNING`: the server's own lines move, not the libraries', whose debug lines hold whole request and reply bodies. Every line the SDK writes is logged with its text withheld, keeping only its file, line and exception type, since those lines can hold a rejected request, a caller's tool name, or a `Host` or `Origin` header it refused. The web server's access line is off, since it holds the path and query a caller chose. A call that never reaches its tool, such as an unknown tool name or an argument the SDK refuses, writes one `tool <name> failed` line, with `<unknown>` for a name this server does not have | `INFO` |
| `WATCHWIRE_LOG_SWITCH` | Switch file that moves the level while the server runs. Read on each tool call and each poller tick. A line `DEBUG`, `INFO` or `WARNING`, optionally with `until=<ISO time>`. With no `until=` a raised level ends 60 minutes after the file was written. `ERROR` is refused | `~/.config/log-switch/watchwire-mcp` |
| `WATCHWIRE_LOG_MAX_BYTES` | Size at which `deploy/rotate_log.py` rotates a log: the log is copied to `<log>.1.gz` and truncated in place. A value that is not a whole number of 1 or more is replaced by the default, with one `WARNING` line on stderr, and the run goes on | `10485760` (10 MiB) |
| `WATCHWIRE_LOG_KEEP` | Rotated files kept per log; a rotated file numbered above this is deleted. A bad value is replaced by the default, as for `WATCHWIRE_LOG_MAX_BYTES` | `5` |
| `WATCHWIRE_LOG_MAX_DAYS` | A rotated file older than this many days is deleted, whatever its number. A bad value is replaced by the default, as for `WATCHWIRE_LOG_MAX_BYTES` | `14` days |
| `WATCHWIRE_AGENT_URL` | Host agent base url (the service that hands a wake to a session). Set it to deliver wakes with your own agent and no isaac checkout. Unset uses the isaac `node_whisper` library and adds no routes. Accepts https, or http to a loopback host, with no path | unset |
| `WATCHWIRE_RELAY_BEARER` | Bearer the service sends to the agent at `WATCHWIRE_AGENT_URL`, as `watchwire-relay`. At least 32 characters, never the admin token. Fed by the deploy; never logged. Read once at start, then removed from the environment, so no subprocess inherits it | unset |
| `WATCHWIRE_RELAY_BEARER_ENTRY` | Name of the vault entry the service reads the relay bearer from at start, when `WATCHWIRE_AGENT_URL` is set and `WATCHWIRE_RELAY_BEARER` is not. An entry it cannot read, or a value under 32 characters, stops the start. The deploy sets it from `WATCHWIRE_DEPLOY_RELAY_BEARER_ENTRY` | unset |
| `WATCHWIRE_AZ_BIN` | Path of the `az` binary an `azure` watch runs; unset uses `az` on `PATH` | unset |
| `WATCHWIRE_MCP_URLS` | `name=url` pairs, comma-separated, for MCP servers at their own address; `https`, or `http` to a loopback host. It gives an address only: an `mcp` watch still needs the name in `WATCHWIRE_MCP_SERVERS` | unset |
| `WATCHWIRE_MCP_BEARERS` | Secret. `name=bearer` pairs, comma-separated, for MCP servers that do not take the admin bearer; every other server gets the admin bearer. Fed by the deploy, as an environment value or the file `/run/secrets/WATCHWIRE_MCP_BEARERS`; never logged. A file `/run/secrets/WATCHWIRE_MCP_BEARER.<server>` holding only that server's bearer does the same for one server; naming a server both ways stops the start. Read once at start, then removed from the environment | unset |
| `WATCHWIRE_OWNER` | The session a refusal tells agents to ask when a source or server is not wired | "this service's owner" |
| `WATCHWIRE_MAIL_MCP` | The MCP server a `mail` watch reads through, by the name it has in `WATCHWIRE_MCP_URLS` or under the MCP base. It must serve `mail_search` and `mail_list` | `az-teams-mcp` |
| `WATCHWIRE_MCP_SERVERS` | Comma-separated MCP mount names an `mcp` watch may call, each at its `WATCHWIRE_MCP_URLS` address or the MCP base; unset allows none | unset |
| `WATCHWIRE_AGENT_TAGS` | Comma-separated agent chat tags the built-in pattern does not match: one with no hyphen, such as `robot` for posts that open with `[robot]`, or one with a capital letter, such as `Helper-Bot`. A chat watch skips them like hyphenated lower-case tags. The deploy sets it from `WATCHWIRE_DEPLOY_AGENT_TAGS` | unset |
| `WATCHWIRE_TIMER_FLOOR` | The shortest repeat a timer may have: a whole number and a unit, such as `4h`. `watch_add` refuses a shorter `every`, `watch_tick` a shorter `next_in` on a repeating timer, and at start each stored timer that repeats more often is raised to it. Any other value stops the start. The deploy sets it from `WATCHWIRE_DEPLOY_TIMER_FLOOR` | unset: a minute |
| `WATCHWIRE_PROBE_HOSTS` | Comma-separated hosts a probe may reach; unset allows none | unset |
| `WATCHWIRE_PROBE_AUTH_HOST` | The one host that may get `WATCHWIRE_PROBE_BASIC_AUTH`, by name, over https on port 443. Not a secret | unset (basic auth refused) |
| `WATCHWIRE_PROBE_BASIC_AUTH` | The `user:password` a probe with `auth: "basic"` sends, only to an allowed host; fed by the deploy; never logged. Read once at start, then removed from the environment, so no subprocess inherits it | unset |

## Files

- `watchwire_mcp/server.py`: MCP server, the nine tools and the admin-token gate
- `watchwire_mcp/store.py`: SQLite store for watches, events and node process reports
- `watchwire_mcp/poller.py`: polling loop and the readers it installs for `github` and `process`
- `watchwire_mcp/health.py`: the container's health check, red when the web half does not answer or the poll loop has stopped, and the watchdog that ends the service when the loop is stuck
- `watchwire_mcp/engine.py`: the watch engine, which keeps one cursor per watch
- `watchwire_mcp/watch.py`: the watch call helpers and the chat poll
- `watchwire_mcp/mcpcall.py`: minimal streamable-HTTP client for other MCP servers
- `watchwire_mcp/reading.py`: the one read behind `watch_now` and the `now` in a `watch_add` answer
- `watchwire_mcp/digest.py`: the wake digest text
- `watchwire_mcp/wake.py`: owner wake-up, with each watch's instructions
- `watchwire_mcp/config.py`: environment-driven configuration and logging setup
- `watchwire_mcp/adapters/`: one module per watch source except `chat`, which lives in `watch.py`: 18 modules, 19 sources
- `pusher/`: the process pusher, its example config, a macOS launchd example and a Linux systemd example
- `outside/`: the outside check, with its example config and launchd example
- `examples/wake_receiver.py`: a small delivery agent that prints each wake
- `deploy/`: a deploy script with its systemd unit, and an example compose file
- `evaluations/`: ten read-only questions with checked answers, and `serve.py`, which serves the tools over stdio on fixed data
- `tests/`: the suite. `tests/test_docs.py` checks that the documents still match the code

Update this when: a tool, a source, a check kind or a setting is added, removed or renamed.
