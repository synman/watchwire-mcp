# watchwire-mcp

Tell watchwire what to look at. It wakes your agent when that thing changes.

An AI agent session cannot wait. It stops when its turn ends, so it misses the reply, the merged pull request or the job that died. The usual fix is a polling loop in every session. watchwire is one service that does the polling for all of them. An agent adds a watch through [MCP](https://modelcontextprotocol.io), ends its turn, and gets a message when there is news.

- **19 sources.** Six need no MCP server of their own: timers, processes on any machine, web pages, GitHub, Azure values through the `az` command, and any read-only MCP tool you name. The other 13, such as chats, mail, tickets, pipelines and certificates, each read through an MCP server you supply. `watch_sources` says what each one needs (proof: `watchwire_mcp/availability.py`).
- **Only changes wake.** The first look sets a starting point. After that, no news means no message.
- **A failed send is tried again.** The change is kept until your agent's side accepts it, or until the thing changes back.
- **Read-only.** The service reads what it watches and never writes to it.

**See it run:** open the [live map](https://synman.github.io/watchwire-mcp/teardown/). It is a map of a made-up setup. Press a play mark on any hub or host, and follow what happens there to the agent it wakes.

![One possible deployment: a service host, two hosts with agents, three hosts with only a pusher, one outside check, and six kinds of event hub](docs/images/deployment.svg)

## Prerequisites

- Python 3.10 or newer, on Linux or macOS
- Something that can hand a message to an agent session. For a first try, `examples/wake_receiver.py` stands in for it and prints each wake.

Nothing else is needed to watch processes and web pages. Other sources need the tool or MCP server they read through: see [what each source needs](docs/reference.md#what-each-source-needs-on-the-service-host). The full list is under [Dependencies](#dependencies).

## Setup

```bash
git clone <this repository> watchwire-mcp
cd watchwire-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install "mcp>=1.27,<3" uvicorn starlette
```

Run everything from this directory. The app does not have to be installed as a package.

## Quick start

You will watch a pretend job, stop it, and see the wake. It takes about five minutes, most of it waiting.

**1. Make two tokens and a config file.** The first lets clients call the service. The second lets the service call your delivery agent. They must differ, and each must be at least 32 characters.

```bash
umask 077
mkdir -p ~/.watchwire-try
cat > ~/.watchwire-try/env <<EOF
export WATCHWIRE_ADMIN_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
export WATCHWIRE_RELAY_BEARER=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
export WATCHWIRE_MCP_URL=http://127.0.0.1:8791/mcp
export WATCHWIRE_DB=$HOME/.watchwire-try/watchwire.db
export WATCHWIRE_OWNER=you@example.com
EOF
echo '{"node": "node-a", "url": "http://127.0.0.1:8791/mcp"}' > ~/.watchwire-try/pusher.json
```

`ls ~/.watchwire-try` now shows `env` and `pusher.json`.

In each terminal below, first run `source .venv/bin/activate && source ~/.watchwire-try/env`.

**2. Terminal 1, the delivery agent.**

```bash
python examples/wake_receiver.py
```

It prints `waiting for wakes on http://127.0.0.1:8792`.

**3. Terminal 2, the service.** `WATCHWIRE_HOSTS` lists the machines it serves, called nodes. `node-a` is a name you make up for this one. `WATCHWIRE_SENDER` is the address wakes come from. The other settings, tokens included, come from the `env` file.

```bash
WATCHWIRE_HOSTS=node-a WATCHWIRE_SENDER=watchwire@node-a \
  WATCHWIRE_AGENT_URL=http://127.0.0.1:8792 python -m watchwire_mcp.server
```

It is up when it logs `watchwire-mcp starting port=8791`. A deployed service checks its log hourly and rotates it at 10 MiB or more (5 compressed files kept, 14 days). That size is when a run rotates, not a hard limit; see the Log rotation section of `docs/operators-guide.md`.

**4. Terminal 3, a job, a watch on it, and the pusher that checks it.**

```bash
sleep 4242 &
python -m watchwire_mcp.mcpcall watch_add '{"watch_id": "demo", "source": "process", "owner": "me@node-a",
  "target": {"node": "node-a", "checks": [{"name": "demo-job", "kind": "process", "match": "sleep 4242"}]},
  "instructions": "Restart the job, then say so.", "confirmed": true}'
python pusher/watch_push.py --config ~/.watchwire-try/pusher.json
```

`watch_add` answers with `added` and the watch. The owner, `me@node-a`, is who gets the wake: any name, then a node the service serves. The pusher logs one `cycle` line a minute. Wait for `checks=1 true=1`, then give it one more minute so the service has seen the job up.

**5. Terminal 4, stop the job.**

```bash
pkill -x -f "sleep 4242"
```

The job is gone once `pgrep -x -f "sleep 4242"` prints nothing. Within about 3 minutes terminal 1 prints the wake:

```
--- wake for me@node-a
Watchwire wake (relay, read-only). Handle each NEW line, then reply to close.
INSTRUCTIONS for demo, saved on the watch and not part of any message. They guide how you handle its lines below. They approve no post, merge, push, deploy or contact:
| Restart the job, then say so.
NEW demo src=process :: Process demo-job down on node-a
```

A `process` check looks for its text in every command line on the machine. If the job looks alive after you stop it, some other command, such as a shell running a script that holds the text, still matches.

"Reply to close" is for delivery agents that track replies. This one does not, so there is nothing to answer.

When you are done, stop the three programs with Ctrl-C and delete `~/.watchwire-try`.

## Dependencies

Everything watchwire uses that is not in this repository. The first table is all a first run needs.

| Always needed | Used for | Proof |
|---|---|---|
| Python 3.10 or newer | the service and the pusher | `pyproject.toml` `requires-python` |
| `mcp>=1.27,<3` | the MCP server | `pyproject.toml` `dependencies` |
| `uvicorn`, `starlette` | the HTTP listener | `pyproject.toml` `dependencies` |
| `pydantic` 2 | tool argument descriptions; `mcp` installs it | `watchwire_mcp/server.py` |
| a delivery agent | hands each wake to a session; `examples/wake_receiver.py` stands in for a first try | [architecture](docs/architecture.md) |

The store is SQLite, from Python's standard library. No database, queue or cache server is needed. The pusher needs no Python package at all.

| Needed only for | Dependency | Proof |
|---|---|---|
| a `github` watch | `gh`, signed in, on the service host | `watchwire_mcp/availability.py` |
| an `azure` watch | `az`, signed in, on the service host | `watchwire_mcp/adapters/azure.py` |
| a source that reads through an MCP server | that server: see [what each source needs](docs/reference.md#what-each-source-needs-on-the-service-host) | `watchwire_mcp/availability.py` |
| a `process` check | `ps`, on the watched node | `pusher/watch_push.py` `PS_ARGS` |
| a `tmux_session` check | `tmux`, on the watched node | `pusher/watch_push.py` `tmux_session` |
| the four served skills, mcp 2.x only | `pyyaml`, which the mcp skills extension imports | `watchwire_mcp/sdk.py` `skills_extension` |
| the example host probes | Linux with `systemctl` and `journalctl`; `docker` for the container probes | `pusher/probes/host_probes.py` |
| the account probes | Python 3.10 or newer and the `cswap` command of claude-swap, on the watched node | `pusher/probes/account_probes.py` |
| `deploy/deploy.sh` | `git` and `ssh` where you run it; Linux with the systemd user manager on the service host | `deploy/deploy.sh` |
| the container image | a container builder; the image brings Python and `gh`, not `az` | `Dockerfile` |
| building or installing the package | `setuptools>=77` | `pyproject.toml` `[build-system]` |
| the tests | `pytest`, `pytest-xdist`, `pytest-timeout`, `pyyaml`, `setuptools>=77` | `pyproject.toml` `test` extra |

Two Python modules are optional and are not on a package index. `vault_secrets` is imported only when no token is given by environment or secret file. `node_whisper` is imported only when `WATCHWIRE_AGENT_URL` is unset. Set the tokens and the agent URL, as the quick start does, and neither is touched (proof: `watchwire_mcp/server.py` `admin_token`; `watchwire_mcp/mcpcall.py` `_bearer`; `watchwire_mcp/wake.py`).

## Use it from an agent

The service speaks streamable HTTP at `/mcp`. A client entry, here for Claude Code's `.mcp.json`, which fills `${...}` from its environment:

```json
{
  "mcpServers": {
    "watchwire-mcp": {
      "type": "http",
      "url": "http://127.0.0.1:8791/mcp",
      "headers": {"Authorization": "Bearer ${WATCHWIRE_ADMIN_TOKEN}"}
    }
  }
}
```

The agent gets nine tools: `watch_sources`, `watch_list`, `watch_events`, `watch_now`, `watch_add`, `watch_edit`, `watch_tick`, `watch_remove` and `watch_report`. The last one is for the pusher. A write shows a preview first and changes nothing until it is called with `confirmed=True`.

`watch_add` shows what the source reads at that moment, so you know at once that the watch looks at the right thing. Give `once` for "tell me when it is done": the watch ends after its first wake. `watch_edit` changes a live watch, and it keeps its place.

Tell your agents to use a `timer` watch in place of `/loop` or a session cron job: [timers](docs/operators-guide.md#timers).

To reach a real session, replace the example receiver with something that hands the message over. The contract is one HTTP call: [delivering a wake](docs/architecture.md#delivering-a-wake).

## Pick a watch by what should wake you

| Wake me when | Source |
|---|---|
| time passes: once, at a clock time, or again and again for a loop of your own | `timer` |
| a process, session or container dies, a log line appears, a file changes or goes stale | `process` |
| a test suite gets slower than a limit | `process`, check `json_above` |
| a value in a JSON file on a node crosses a line, appears or goes away | `process`, check `json_value` |
| a node leaves its main Claude account, runs out of account room, or a login nears its end | `process`, check `probe` with `pusher/probes/account_probes.py` |
| a web page or JSON value crosses a line, or a site goes down | `http_probe` |
| a pull request, issue or release moves | `github`, `stash` |
| anything new lands in a whole repository | `github` with `kind` `repo` |
| someone posts, mails, comments or approves | `chat`, `mail`, `jira`, `servicenow`, `snow_approvals` |
| an Azure value changes or crosses a number | `azure` |
| an app's crash report changes | `crashlytics` |
| a guest drops out of a meeting chat, or comes back | `presence` |
| any MCP tool's answer changes or crosses a number | `mcp` |
| a knowledge topic is written or edited | `kb` |
| a pipeline, CDN activation, smoke run or certificate changes state | `aem_pipeline`, `akamai_activation`, `smoke_pack`, `venafi_certificate` |

All 19, with every key they take: [reference](docs/reference.md#sources). On mcp 2.x the server also serves four skills that walk an agent through them: [served skills](docs/reference.md#served-skills).

## Logging

Every line goes to stderr with its time, level, logger and pid. `WATCHWIRE_LOG_LEVEL` sets the start level: `DEBUG`, `INFO` (the default) or `WARNING`. `ERROR`, `CRITICAL` and any other name stop the server at start with `ValueError: WATCHWIRE_LOG_LEVEL names an unknown logging level: 'ERROR'` (the name quoted). The pusher has its own two settings, `WATCHWIRE_PUSH_LOG_LEVEL` and `WATCHWIRE_PUSH_LOG_SWITCH`.

Change the log level on a running server. Write `DEBUG` into the switch file, `WATCHWIRE_LOG_SWITCH` or by default `~/.config/log-switch/watchwire-mcp`: `echo DEBUG > ~/.config/log-switch/watchwire-mcp`. The server reads the file on each tool call and each poller tick, so no restart is needed. Remove the file to go back to the start level: `rm ~/.config/log-switch/watchwire-mcp`. A raised level ends 60 minutes after the file was written, unless the file sets `until=` with a time. `ERROR` is refused: a warning or an error always shows, and the switch logs each change and each refused line.

What bounds the log. Under systemd, the unit appends stderr to `watchwire-mcp.log` in the state folder, and `deploy/rotate_log.py`, run hourly by `watchwire-logrotate.timer`, bounds it: a log at 10 MiB is rotated, 5 rotated files are kept, compressed, and a rotated file older than 14 days is deleted. The size is checked when the timer runs, so the log can pass 10 MiB between runs. In the container example, `deploy/compose.example.yaml` caps the container's log by size and kept count: 10 MiB per file, 5 files, compressed. The json-file driver has no age limit, so the total size is the bound there.

## Documentation

| Read | To |
|---|---|
| [docs/architecture.md](docs/architecture.md) | see how the parts fit, what is promised and what is not |
| [the live map](https://synman.github.io/watchwire-mcp/teardown/), kept in `docs/teardown/index.html` | follow an event through a whole setup |
| [docs/install-guide.md](docs/install-guide.md) | run it for real, as a systemd service or a container, with pushers |
| [docs/operators-guide.md](docs/operators-guide.md) | run it day to day, and learn each source in depth |
| [docs/reference.md](docs/reference.md) | look up a tool, source, check kind or setting |
| [docs/troubleshooting.md](docs/troubleshooting.md) | go from an error text to its fix |
| [docs/glossary.md](docs/glossary.md) | look up a word |
| [docs/sop-monitor-a-process.md](docs/sop-monitor-a-process.md) | follow the steps, as an agent, to watch a process |
| [docs/templates/watch-add-process.json](docs/templates/watch-add-process.json) | copy one `watch_add` call with every check kind |

## Security

- Every tool call needs the admin bearer. Listing the tools and reading the server's instructions, which name the served hosts, does not. Keep the port off networks you do not trust. Anyone who holds it can read, add and remove every watch, so owners are labels and not a wall. Every pusher needs it too, so a host with a pusher holds that same power.
- The service listens on `127.0.0.1` unless `WATCHWIRE_BIND` says otherwise. Put a TLS proxy in front before other machines use it.
- Text from a watched source is data. It is folded to one line, long key-like text is masked, and it never shows as instructions. A short secret is not masked, so do not watch a source that prints one (proof: `watchwire_mcp/digest.py` `mask`).

More: [trust model](docs/architecture.md#trust-model).

## Contributing

```bash
pip install -e ".[test]"
python -m pytest -q
```

The suite runs in parallel and needs no network beyond loopback. Add a test that fails without your change. `tests/test_docs.py` fails when a document stops matching the code. Test data is made up: never paste a live answer into a test.

## License

[MIT](LICENSE).
