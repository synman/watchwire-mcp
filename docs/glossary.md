# watchwire-mcp glossary

The words the other documents use.

- **agentic host**: a machine that runs agent sessions, which add watches and get woken.
- **delivery agent**: the program that hands a wake to the session it names. You bring it; `examples/wake_receiver.py` is a small one. The code and logs call it the host agent (proof: `watchwire_mcp/wake.py` `agent_writer`).
- **deterministic host**: a machine with no agent, only services and scheduled jobs. It may run a pusher or the service.
- **event hub**: any system where things happen that a watch can read, such as a chat, a code host or a cloud account.
- **arm**: to record a starting point without waking anyone. A watch arms on its first poll.
- **cursor**: the last state a watch saw, kept in the store. A poll compares the new state with it.
- **edge**: the moment a true or false answer flips. Most checks wake on an edge, not on a state.
- **ingress**: the TLS proxy in front of the service, when other machines use it.
- **isaac**: the agent toolkit watchwire was first built for. It is optional. Its `node_whisper` library can deliver wakes, and its vault can hold the bearer.
- **MCP**: the Model Context Protocol, the standard way an agent calls tools on a server.
- **mount**: the name of an MCP server the service reads through, such as `kb-mcp`. It is the last part of the server's address under `WATCHWIRE_MCP_BASE`, or a name in `WATCHWIRE_MCP_URLS`.
- **outside check**: `outside/outside_check.py`, which tells from another machine when the service host is down.
- **service host**: the machine the service runs on.
- **whisper**: isaac's word for a message between agent sessions. A wake is one.

- **`bad_checks`**: failures in a row before a check reads false. Default 2, set in the pusher config (proof: `pusher/watch_push.py` `load_config`, `debounce`).
- **bearer**: the `Authorization: Bearer` header that every tool call needs. Its value is `WATCHWIRE_ADMIN_TOKEN`, or the `mcp-admin-token` entry of isaac's vault when that is unset, and no document carries the value (proof: `watchwire_mcp/server.py` `AdminTokenGate`).
- **`changed`**: a check kind that is true while the files matched by a glob under `~/` are unchanged since the pusher's baseline. Its true-to-false edge wakes `Check <check> changed on <node>` (proof: `pusher/watch_push.py` `changed`; `watchwire_mcp/adapters/process.py` `diff`).
- **check**: one named test that the pusher runs on its node. It has a `name`, a `kind` and the kind's fields (proof: `watchwire_mcp/checks.py` `validate_check`).
- **confirmed**: the write guard on `watch_add`, `watch_edit`, `watch_tick`, `watch_remove` and `watch_report`. False returns a preview and changes nothing; true makes the change (proof: `server.py`).
- **days**: the optional lifetime of a watch, in days. Omitted means no expiry, except on a `timer`, which then ends after 30 days. It applies to every source, chat included (proof: `server.py` `watch_add`; `store.py` `add`).
- **debounce**: the rule that holds a check's state until `bad_checks` runs in a row agree (proof: `pusher/watch_push.py` `debounce`).
- **default_entry**: the vault setting that names the entry the pusher reads its bearer from, used only when `WATCHWIRE_ADMIN_TOKEN` is unset or blank. Unset, it names `bearer-token`, so set it to the name of the entry that holds the token (proof: `watchwire_mcp/mcpcall.py` `_bearer`).
- **down**: a check whose last run was false after the debounce. The wake reads `Process <check> down on <node>` (proof: `watchwire_mcp/adapters/process.py` `diff`).
- **EXPIRED line**: the wake sent when a watch's `days` run out. The text is `EXPIRED <watch-id> src=process :: watch ended at its end time` (proof: `watchwire_mcp/engine.py` `_poll_one`).
- **heartbeat_file**: a check kind that is true when a file under `~/` was modified within `max_age` seconds (proof: `watchwire_mcp/checks.py` `KINDS`).
- **`host_probes.py`**: the stdlib script at `pusher/probes/host_probes.py` that a `probe` check can run on a Linux host. Its subcommands report uptime, the last boot, kernel log lines, a file's match count, failed systemd units, unhealthy containers and a process stuck at full CPU with no reads, exiting 0 healthy, 1 unhealthy or 2 on a failed read (proof: `pusher/probes/host_probes.py` `main`).
- **HOSTS**: the node names the service serves, set by `WATCHWIRE_HOSTS` as a comma list. The service refuses to start without it (proof: `watchwire_mcp/config.py` `HOSTS`; `deploy/compose.example.yaml`).
- **`azure`**: a watch source that runs one named check: up to 5 read-only `az` commands, with no shell, and a predicate on their JSON answer (`appears`, `disappears`, `changes`, `above`, `below`, `expr`). The check lives in the watch target (proof: `watchwire_mcp/adapters/azure.py`).
- **`mcp`**: a watch source that calls one tool on an MCP mount named in `WATCHWIRE_MCP_SERVERS`, only when that server lists the tool with `readOnlyHint` true, picks values out of the answer with `select` and `starts_with`, and tests the same predicates as `azure` (proof: `watchwire_mcp/adapters/mcp.py`).
- **`http_probe`**: a watch source that GETs a url every poll, only on a host in the allowlist `WATCHWIRE_PROBE_HOSTS`, which allows none when unset, reads one value by `json_path` or `pattern`, and wakes only when the `when` predicate turns true or false, or reachability changes. A value change that keeps the predicate wakes nobody (proof: `watchwire_mcp/adapters/http_probe.py` `diff`).
- **instructions**: optional text saved on a watch, at most 4000 characters, that every wake from it shows on `| ` lines under an `INSTRUCTIONS for <watch-id>` heading. They tell the woken agent how to handle what came in and approve nothing (proof: `watchwire_mcp/server.py` `clean_instructions`; `watchwire_mcp/wake.py` `wake_body`).
- **interval**: seconds between pusher cycles. Default 60 (proof: `pusher/watch_push.py` `load_config`).
- **kind**: the type of a check: `tmux_session`, `process`, `heartbeat_file`, `log_match`, `changed`, `probe`, `json_above` or `json_value` (proof: `watchwire_mcp/checks.py` `KINDS`).
- **`json_above`**: a check kind that is true when the newest usable JSON file a glob matches holds a number above a limit, such as a test suite's time (proof: `pusher/watch_push.py` `json_above`).
- **`json_value`**: a check kind that is true while one value picked from a JSON file on the node meets a test, such as a number below a line or a key that is present (proof: `pusher/watch_push.py` `json_value`).
- **`kb`**: a watch source that follows one knowledge topic and wakes each time its text is written, edited or removed (proof: `watchwire_mcp/adapters/kb.py`).
- **lifecycle close**: the end of a record that makes its watch closed and sends a `CLOSED` line. `github` closes on a pull request or an issue that closes. Only four adapters can do it: `github`, `jira`, `servicenow` and `stash` (proof: `grep -n closed watchwire_mcp/adapters/*.py`).
- **`mail`**: a watch source that runs one mailbox search and wakes on each new message it finds, with the sender, subject and time but never the body (proof: `watchwire_mcp/adapters/mail.py`).
- **`log_match`**: a check kind that is true when the last 64 KiB of a file under `~/` match `regex`. Its false-to-true edge wakes `Check <check> matched on <node>` (proof: `watchwire_mcp/checks.py` `KINDS`; `pusher/watch_push.py` `log_match`).
- **name**: the identifier of a check. It matches `[A-Za-z0-9._:-]{1,64}` and is unique within a watch (proof: `checks.py` `NAME_RE`, `validate_checks`).
- **node**: a served host, one of `HOSTS`, that runs a pusher and carries process checks (proof: `config.py` `HOSTS`).
- **once**: a setting of a watch that ends it after its first wake, with a `CLOSED` line that says so (proof: `watchwire_mcp/poller.py` `_end_once`).
- **owner**: the session that receives a watch's wakes. "The service owner" is something else: whoever runs the service, named by `WATCHWIRE_OWNER`. A watch's owner is written `session@host` with a served host (proof: `config.py` `owner_host_ok`).
- **node-local probe**: a `probe` script that lives only on one pusher node, outside this repository, as a stopgap for a check no source serves. It cannot be requested through `watch_add`, and each one is listed in the register in `docs/operators-guide.md` Node-local probes.
- **pending**: the state of a check name absent from a fresh report. It is neither down nor up and wakes nobody (proof: `watchwire_mcp/adapters/process.py` docstring).
- **`probe`**: a check kind that is true when the command the pusher config's `probes` map names exits 0. The service sends only the probe name, never a command. Its edges wake the owner like a `process` check: `Process <check> down on <node>` and `Process <check> up again on <node>` (proof: `pusher/watch_push.py` `probe`, `run_check`; `watchwire_mcp/adapters/process.py` `diff`).
- **`process`**: a check kind that is true when a process command line contains the text `match`. It is also the name of the watch source that carries checks (proof: `checks.py` `KINDS`; `store.py` `SOURCES`).
- **pusher**: the program on a node, `pusher/watch_push.py`, that runs the node's checks every `interval` seconds and pushes the results with `watch_report` (proof: `pusher/watch_push.py`).
- **pusher bearer**: the bearer the pusher sends. It is `WATCHWIRE_ADMIN_TOKEN` from the environment when set, read once and removed from the environment at start; otherwise the vault entry named by `default_entry` (proof: `watchwire_mcp/mcpcall.py` `_bearer`; `pusher/watch_push.py` `main`).
- **report**: the process results one node pushed in its last `watch_report`. At most 128 entries. The service keeps only the latest one per node (proof: `store.py` `put_report`; `server.py` `watch_report`).
- **S2 whisper**: the severity the service's instructions give to a wake. The wake is sent as a `task` whisper from `WATCHWIRE_SENDER`, or through the host agent as `watchwire-relay` when `WATCHWIRE_AGENT_URL` is set, and the owner must reply to close it (proof: `watchwire_mcp/server.py` `INSTRUCTIONS`; `watchwire_mcp/wake.py` `send`).
- **`skip_openings`**: an optional key of a chat watch, a list of plain strings. A post that opens with one wakes nobody (proof: `watchwire_mcp/watch.py` `poll_once`).
- **source**: the kind of record a watch follows. There are 19, listed by `watch_sources` (proof: `watchwire_mcp/store.py` `SOURCES`).
- **stale**: a node's report that is older than `stale_after`, or missing (proof: `watchwire_mcp/adapters/process.py` `snapshot`).
- **`stale_after`**: seconds after which a node's report counts as stale. Default 300 (proof: `watchwire_mcp/adapters/process.py` `DEFAULT_STALE_AFTER`).
- **target**: the object a watch carries. For a process watch it holds `node`, `checks` and optional `stale_after` (proof: `watchwire_mcp/server.py` `SOURCE_FIELDS`).
- **`tmux_session`**: a check kind that is true when `tmux has-session -t <session>` exits 0 (proof: `watchwire_mcp/checks.py` `KINDS`; `pusher/watch_push.py` `tmux_session`).
- **union**: the node's check list is the union of the checks on all of its active process watches, sorted by name. A name held twice keeps its first definition by watch id. The union holds at most 128 names, and `watch_add` refuses a watch that would pass that (proof: `watchwire_mcp/server.py` `_check_process_target`; `watchwire_mcp/store.py` `node_checks`).
- **up**: a check whose last run was true. The wake reads `Process <check> up again on <node>` when a down check comes back (proof: `process.py` `diff`).
- **wake**: the message sent to an owner when a watch sees a change. It is one `task` whisper per owner per poll (proof: `watchwire_mcp/wake.py` `send`; `poller.py` `step`).
- **tick**: one wake from a `timer` watch. The owner may answer it with `watch_tick` (proof: `watchwire_mcp/adapters/timer.py`).
- **watch**: one record that the service polls for an owner. It has an id, a source, a target, an owner, an expiry and a cursor (proof: `watchwire_mcp/store.py` `add`).

Update this when: a term is added, renamed or redefined in any document in `docs/`, or the source it is proven from changes.
