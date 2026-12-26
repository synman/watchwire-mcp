# How watchwire works

For anyone who wants to run, change or trust it. Three words first. A **node** is a machine the service knows by name. An **owner** is the agent session a watch belongs to, written `session@node`. A **wake** is the message an owner gets. To follow events through a whole setup, open [teardown/index.html](teardown/index.html).

## The parts

| Part | Runs on | Does |
|---|---|---|
| Service | one host | holds the watches, polls them, sends wakes, serves the MCP tools |
| Pusher | each host whose processes matter | runs that host's checks and reports true or false |
| Delivery agent | wherever wakes must land | hands a wake to the session it names. You bring this |
| Outside check | one other host | says when the service's own host is down. See [how to run it](operators-guide.md#outside-check) |

Only the service is required. A pusher is needed only for `process` watches. The outside check is optional.

## One change, from start to end

1. An agent calls `watch_add` with a source, a target and its own address, such as `reviewer@laptop-1`.
2. The first poll records how things are now. It wakes nobody.
3. The loop looks every 15 seconds for watches that are due. Most are due once a minute. Up to 4 chat reads and 4 other reads run at once.
4. An adapter turns each answer into a small snapshot. The engine compares it with the saved one, the cursor.
5. A difference becomes one line. Lines are grouped, so an owner gets one message a round.
6. The message goes to the delivery agent. Only when it is accepted is the new cursor saved.

(proof: `watchwire_mcp/poller.py` `Poller.step`, `_collect`; `watchwire_mcp/engine.py` `_poll_one`; `watchwire_mcp/wake.py` `send`)

A `process` watch has one more hop. The pusher runs the checks every 60 seconds and sends the answers with `watch_report`. The reply holds the checks that node should run, so adding a check is one `watch_add` and never an edit on the node (proof: `pusher/watch_push.py` `run_cycle`; `watchwire_mcp/store.py` `node_checks`).

## A deployment

![One possible deployment](images/deployment.svg)

This one is made up. The [live map](https://synman.github.io/watchwire-mcp/teardown/) brings the same setup to life. It mixes two kinds of host:

- **Agentic hosts** run agent sessions. They add watches and get woken. `laptop-1` and `agents-1` also run a pusher, so agents can watch each other's sessions.
- **Deterministic hosts** run plain services and scheduled jobs, with no agent. `db-1`, `batch-1` and `nas-1` run only a pusher. `watch-1` runs only the service. `edge-1` checks from outside that `watch-1` is up.

The event hubs on the left are read from `watch-1`. They need nothing installed, no webhook and no way in. The pushers call out to the service, so a watched host opens no port. Two things listen: the service, on `WATCHWIRE_PORT`, and your delivery agent, which only the service calls.

Start smaller. The [quick start](../README.md#quick-start) runs the service, a pusher and a delivery agent on one machine.

## What it promises

| Promise | How | Proof |
|---|---|---|
| A failed send is tried again | the cursor is saved only after the wake is accepted, so the next poll finds the change again | `poller.py` `step` |
| One stuck read does not stop the rest | a round waits at most 10 seconds, and the slow read goes on in the background | `tests/test_poller.py::test_a_slow_read_never_holds_up_another_owner` |
| One blip is not an outage | a check reads down only after 2 failures in a row | `pusher/watch_push.py` `debounce` |
| A read that failed is not a miss | a `tmux_session`, `process` or `probe` check the pusher could not read keeps its last value, and reads down only after 5 unread cycles in a row. Its wake says it could not be read, not that it is down. A `heartbeat_file` that cannot be read is a miss | `pusher/watch_push.py` `hold_unread` |
| A dead pusher is noticed | a report older than 300 seconds wakes the owner, if one was ever fresh | `adapters/process.py` `diff` |
| A rate limit is respected | a 429 stops that watch, tells its owner, and is never retried | `engine.py` `_failure` |
| A restart wakes nobody by itself | cursors are in SQLite | `store.py` |
| A timer never piles up | a due timer whose owner is away is kept, and gives one wake on return | `tests/test_adapter_timer.py::test_no_session_holds_one_wake_and_tries_each_minute` |

With the default settings, a dead job reaches its owner in 195 seconds at most: two pusher cycles, one poll gap and one loop tick. That sum leaves out slow reads and slow delivery (worked out in the [operators guide](operators-guide.md#timings)).

## What it does not promise

- **Not every step in between.** It polls. A value that changes and changes back between two looks is not seen. The same holds while sends fail: a change that has reverted by the next try sends nothing.
- **Not exactly once.** If a wake is delivered but the answer is lost, it is sent again. The call carries no id, so make handling a wake safe to repeat.
- **Not a pusher that never worked.** A node that never sent one report wakes nobody. Check a new pusher's log once by hand.
- **Not its own host's outage.** Use the outside check for that.
- **Not two copies.** One service owns one SQLite file. There is no failover.

## Delivering a wake

Set `WATCHWIRE_AGENT_URL` to your delivery agent, `https`, or `http` on loopback. There is one agent for the whole service. When your sessions live on several hosts, that agent passes each wake on to the right one, by the part of `to` after the `@`. For each wake the service makes one call:

```
POST <WATCHWIRE_AGENT_URL>/api/federation/send
Authorization: Bearer <WATCHWIRE_RELAY_BEARER>
Content-Type: application/json

{"from": "watchwire-relay", "to": "reviewer@laptop-1", "type": "task", "body": "<the wake text>", "reply_to": "watchwire-relay"}
```

- **Accepted:** a 2xx answer with a JSON object that has no `error` key, and whose `status`, if any, is not `rejected`, `error`, `failed`, `invalid_to` or `target_not_live`.
- **Not accepted:** anything else, or no answer in 20 seconds. The same change is sent on a later poll, until it is accepted or the watch is removed.

(proof: `watchwire_mcp/wake.py` `agent_writer`, `NOT_SENT`)

`examples/wake_receiver.py` is a complete agent in one file. A useful one passes `body` to the session in `to`: a tmux pane, a queue, a chat bot or a headless agent run. Answer `target_not_live` when the session is gone.

The service also serves two routes to that agent, for the replies an owner sends: `GET /whisper/declaration` and `POST /whisper/deliver`. They take the same bearer the service sends, `WATCHWIRE_RELAY_BEARER`, and refuse the admin one. They are optional: a wake says "reply to close" for agents that track replies, and nothing waits for one. A reply is logged and nothing else happens (proof: `watchwire_mcp/server.py` `add_whisper_routes`).

Without `WATCHWIRE_AGENT_URL`, the service sends through `node_whisper`, a library of isaac, the agent toolkit watchwire was first built for. Then `WATCHWIRE_ISAAC_ROOT` must point at an isaac checkout. You do not need isaac otherwise. In these documents a "whisper" is a message between agent sessions, and a wake is one kind.

## Trust model

- **One admin bearer.** Every tool call needs it. Its holder can do anything the tools can, for any owner. Every pusher needs it to report, so each host with a pusher holds full control of the service. Give it only to sessions and hosts you trust.
- **A forged report is possible** for a holder of that bearer. There is no token per node.
- **Read-only by design.** An `azure` watch takes only read commands. An `mcp` watch calls a tool only when its server marks it read-only, checked again before every run.
- **Checks come from the service, commands do not.** A pusher runs eight fixed kinds of check. A `probe` check sends a name only, and the command behind it is in that node's own config.
- **Secret files are refused.** Path checks turn down key, token and history files. The list is best effort.
- **Wakes can be hostile.** Anyone who can post in a watched chat writes text an agent will read. It arrives on one line, after ` :: `, and is never an order. Saved instructions arrive in their own block, and they approve nothing.
- **Secrets leave the environment at start**, so no child process inherits them. A container can take them as files under `/run/secrets`.

## Add a source

1. First check that `mcp`, `http_probe` or a `probe` check does not already cover it.
2. Write `watchwire_mcp/adapters/<name>.py` in the shape of a small one, such as `kb.py`: `MOUNT`, `MIN_POLL`, a snapshot, and a `diff` that returns the lines.
3. Add the name to `SOURCES` in `store.py` and its keys to `SOURCE_FIELDS` in `server.py`.
4. Add `tests/test_adapter_<name>.py`. Show that the first look is silent, that a change gives one line, and that a repeat gives none.
5. Add it to [reference.md](reference.md). `tests/test_docs.py` counts the sources.

Update this when: the loop's timings, the delivery call, the bearer rules or the adapter shape change.
