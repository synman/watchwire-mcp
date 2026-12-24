# SOP: monitor a process on a node with a watchwire process watch

For an agent that is asked to be woken when a process, a tmux session or a heartbeat file on a served node changes state.

## Scope

You register a `process` watch on the hosted service, verify it, honor its wakes, and remove it. You do not install or change the node's pusher, and you do not touch the node itself.

## When it runs

When an owner asks to be woken about a process, a tmux session or a heartbeat file on a served node.

## Source of truth

- Tool contracts: the `watch_*` tool docstrings in `watchwire_mcp/server.py` and the `INSTRUCTIONS` text.
- Check kinds, fields and name rule: `watchwire_mcp/checks.py`.
- Wake text and timings: `docs/operators-guide.md`.
- Failures: `docs/troubleshooting.md`.

## Preconditions

- You hold the `watch_*` tools and the bearer in your MCP configuration. Do not print or paste the bearer.
- Your owner address is `session@host`, where host is one the service serves; its instructions list them (proof: `config.py` `owner_host_ok`).
- The target node has a pusher pushing to the service. Without one, the watch does not report stale. A stale line fires only when a watch has seen a fresh report and the next report is stale or missing. A watch on a node that never pushes produces no line at all, and the first fresh report later produces `reporting again` (proof: `adapters/process.py` `diff`; `engine.py` `_poll_one`). Confirm with the node's owner that the pusher runs before you rely on a wake.

## Procedure

1. **Choose the kind and fields for each check.** Kinds: `tmux_session` (`session`), `process` (`match`), `heartbeat_file` (`path`, `max_age`), `log_match` (`path`, `regex`), `changed` (`path`), `probe` (`probe`), `json_above` (`path`, `key`, `value`, optional `where`) and `json_value` (`path`, `select`, `op`, optional `value`). A `heartbeat_file`, `log_match`, `changed`, `json_above` or `json_value` path starts with `~/` and has no `..`. A `changed` or `json_above` path may hold glob characters in at most 2 of its `/` parts, and no `**` (proof: `checks.py` `KINDS`, `validate_check`). A `probe` check can name a `host_probes.py` or `account_probes.py` argv in the node's pusher config. Its unhealthy exit and its failed-read exit both reach the service as `false`, so on a `down` wake run the probe by hand first to tell a sick host from a broken probe.
2. **Name each check.** The name matches `[A-Za-z0-9._:-]{1,64}`, and it is unique within the watch. A name the node already holds with another definition is refused (proof: `checks.py` `NAME_RE`; `server.py` `_check_process_target`).
3. **Preview with `watch_add` and `confirmed` false.** Add `instructions` when the woken agent needs steps to follow: see Watch instructions in `docs/operators-guide.md`. The template is `docs/templates/watch-add-process.json`. You get `confirmation_required: true` and the target echoed back. Nothing changes (proof: `server.py` `watch_add`).
4. **Add with `watch_add` and `confirmed` true.** The response is `added`, with the watch but without its cursor (proof: `server.py` `watch_add`).
5. **Verify.** Call `watch_list` with your owner: the watch is listed with `state` `active`. Call `watch_events` with the watch id. An empty list is normal until a change happens, because a healthy check makes no event (proof: `server.py` `watch_list`, `watch_events`).
6. **Allow about 3 minutes before expecting a state.** This is computed from settings, not measured: up to 120 s for the pusher to load and push the new name, then up to 60 s of poll floor and 15 s of tick.
7. **Honor each wake, line by line.** Read every `NEW` line. Do what the `INSTRUCTIONS` lines say, or what the watch was added for. Stay inside the limits under Honoring the pusher. If your delivery agent expects replies, as isaac does with `reply_whisper`, reply to each wake to close it (proof: `docs/operators-guide.md` Wake lines).
8. **Remove with `watch_remove`.** Preview with `confirmed` false, then remove with `confirmed` true. The watch and its stored events are deleted, and the owner must match (proof: `server.py` `watch_remove`). A watch added without `days` never ends by itself, so remove it when the job is done.
9. **Re-add after an `EXPIRED` line.** An `EXPIRED` line arrives only for a watch added with `days`. An expired watch still exists, so `watch_add` refuses its id. Either add again with a new id, or remove the old watch with `watch_remove` first and reuse the id. Either way the old watch's checks are already gone from the node's list, because only active watches count (proof: `server.py` `watch_add`; `store.py` `get`, `node_checks`).

No tool reads a check's current state. You trust a new watch on three facts: `watch_list` shows it `active`, the node's owner confirmed the pusher runs, and the first change produces a wake.

### Worked example: a tmux session

Owner `watcher@node-b` asks to be woken when the tmux session `job-1-session` on `node-b` goes away.

Name the node the session runs on. A check for it on another node reads a false outage. The node also needs a pusher running on it.

Preview (step 3):

```json
{"watch_id": "job-1-tmux", "source": "process", "target": {"node": "node-b", "checks": [{"name": "job-1", "kind": "tmux_session", "session": "job-1-session"}]}, "owner": "watcher@node-b", "confirmed": false}
```

The response has `"confirmation_required": true`. Then the same call with `"confirmed": true` adds the watch (step 4).

When the session stops, the check reads false after two runs in a row. The owner then gets this wake, at most 195 seconds later (computed from settings):

```
Watchwire wake (relay, read-only). Handle each NEW line, then reply to close.
NEW job-1-tmux src=process :: Process job-1 down on node-b
```

When the session returns, the next wake is `NEW job-1-tmux src=process :: Process job-1 up again on node-b`.

## Failure branches

| Failure | Action |
|---|---|
| `watch_add` refuses `check name <name> on node <node> is already defined differently` | Rename your check, or use the identical definition. Do not change another owner's watch. |
| `target missing`, `target has unknown key(s)` or `unknown check kind` | Fix the target against `watch_sources` and `checks.py`, then preview again. |
| `owner host not served` | Correct the owner address to `session@host` with a served host. |
| HTTP 403, or `this tool requires the mcp-admin-token bearer header` | Your configuration lacks the bearer. Route the fix to the owner of your MCP configuration. Do not paste the token. |
| One `report stale` wake | The node's report stopped. Reply to close it, and tell the node's owner. A later `reporting again` wake means it recovered. |
| Wakes `report stale` repeatedly | The node's pusher is not pushing. Route the install or repair to the node's owner. Do not touch the pusher or the node. |
| No wake after a change you expected | See `docs/troubleshooting.md`, the wake rows. |

## Done definition

The SOP is done when all of these hold:

- `watch_list` shows the watch as `active`, or you removed it at the owner's request.
- Every wake you received is handled, and answered if your delivery agent expects replies.
- The watch id and its owner are in your handoff to the owner.
- Any failure above has been routed to its owner, with the exact text.

## Honoring the pusher

- You never edit the pusher's config, and you never touch the node.
- You never reuse a check name on a node for a different definition. The service refuses it anyway.
- You route any install, repair or upgrade of the pusher to whoever runs that node.

Update this when:

- `watchwire_mcp/checks.py` changes `KINDS`, the field rules, `NAME_RE` or `MAX_CHECKS`.
- `watchwire_mcp/server.py` changes a `watch_*` tool, its guards, or `SOURCE_FIELDS`.
- `watchwire_mcp/adapters/process.py` changes its wake text, `MIN_POLL` or `DEFAULT_STALE_AFTER`.
- `watchwire_mcp/engine.py` changes how it emits `EXPIRED` or the poll floor.
- `pusher/watch_push.py` changes its cycle, debounce or its answer handling.
- `docs/templates/watch-add-process.json` changes.
