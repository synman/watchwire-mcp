# watchwire-mcp install guide

How to install, upgrade and remove the service and the pusher. To try it on one machine first, use the [quick start](../README.md#quick-start).

## Choose how to run the service

| Way | Use it when |
|---|---|
| [`deploy/deploy.sh`](#deploy-the-service-with-systemd) | you have a Linux host with systemd that you reach over SSH. It ships a reviewed commit, backs up the store and checks the result |
| [Container](#run-the-service-as-a-container) | you already run containers |

`deploy/deploy.sh` reads the admin token from isaac's vault. It sets up wakes through isaac's `node_whisper`, or through your own delivery agent when `WATCHWIRE_DEPLOY_AGENT_URL` names one. Without isaac, use the container, or run `python -m watchwire_mcp.server` under your own unit with the settings from the [quick start](../README.md#quick-start).

In this guide "the service host" is the machine the service runs on. A pusher is installed on each node by whoever runs that node.

## Prerequisites

Service host, for `deploy/deploy.sh`:

- SSH to the service host by key, working non-interactively. Deploy uses `ssh -o BatchMode=yes` (proof: `deploy/deploy.sh` `remote`).
- The systemd user manager, so `systemctl --user` works for the deploying user (proof: `deploy/deploy.sh` step "is watchwire-mcp-http.service installed").
- A Python venv at `~/.virtualenvs/main/bin/python3`, or the path set in `WATCHWIRE_DEPLOY_PYTHON`, where `import mcp, uvicorn, starlette, pydantic` works. Deploy checks this first (proof: `deploy/deploy.sh` step "the shared venv imports"). The app needs `mcp>=1.27,<3`, `uvicorn` and `starlette` (proof: `pyproject.toml`).
- The vault entry `mcp-admin-token` on the service host, readable by the unit's user. The service reads it at start and refuses to start without it (proof: `watchwire_mcp/server.py` `main`, `admin_token`; `deploy/watchwire-mcp.service` header). Name the entry only; do not paste its value into a session.
- A git checkout of this app. Deploy ships the committed tree with `git archive`, never the working tree (proof: `deploy/deploy.sh` step 3).
- The hostname the ingress serves the service at, set as `WATCHWIRE_DEPLOY_PUBLIC_HOST`. The unit gets it as `WATCHWIRE_PUBLIC_HOST` (proof: `deploy/watchwire-mcp.service`, `deploy/deploy.sh` step 4).

Each node that runs the pusher:

- Python 3. The pusher's own imports are standard library plus `watchwire_mcp`'s checks and client modules (proof: `pusher/watch_push.py` imports).
- For `tmux_session` checks, `tmux` installed, with its directory in the `PATH` of the launchd plist or the systemd unit (proof: `pusher/watchwire-push.plist.example`).
- Without `WATCHWIRE_ADMIN_TOKEN`, the isaac vault services directory `~/ai/claude-isaac/security/node-vault-mcp/services`. Without `WATCHWIRE_ADMIN_TOKEN` in its environment, the pusher imports `vault_secrets` from it when it makes its first call (proof: `watchwire_mcp/mcpcall.py` `_bearer`).
- A pusher started with `WATCHWIRE_ADMIN_TOKEN` set in its environment needs no vault and no `default_entry` (proof: `watchwire_mcp/mcpcall.py` `_bearer`; `watch_push.py` `main` removes the variable with `take_secrets`).
- Without `WATCHWIRE_ADMIN_TOKEN` in the pusher's environment, the vault setting `default_entry` names the vault entry that holds the `mcp-admin-token` value. Without it the service refuses every push (proof: `mcpcall.py` `_bearer`, default `bearer-token`).

## Deploy the service with systemd

Settings come from the environment only. Nothing is written into the repo (proof: `deploy/deploy.sh` header):

| Variable | Required | Default |
|---|---|---|
| `WATCHWIRE_DEPLOY_HOST` | Yes | None. The ssh destination of the service host. |
| `WATCHWIRE_DEPLOY_PUBLIC_HOST` | Yes | The hostname the ingress serves the service at, no scheme or port. |
| `WATCHWIRE_DEPLOY_MCP_SERVERS` | No | Comma list of MCP mount names an `mcp` watch may call. The unit gets it as `WATCHWIRE_MCP_SERVERS`. Empty allows none. |
| `WATCHWIRE_DEPLOY_AGENT_TAGS` | No | Comma list of agent chat tags with no hyphen or with a capital letter. The unit gets it as `WATCHWIRE_AGENT_TAGS`. |
| `WATCHWIRE_DEPLOY_TIMER_FLOOR` | No | The shortest repeat a timer may have, at most 366 days, such as `4h`. Leave it unset for none. The unit gets it as `WATCHWIRE_TIMER_FLOOR`. |
| `WATCHWIRE_DEPLOY_AGENT_URL` | No | Base url of the agent that delivers each wake: `https`, or `http` to a loopback host, with no path. Leave it unset to use isaac's `node_whisper`. The unit gets it as `WATCHWIRE_AGENT_URL`. |
| `WATCHWIRE_DEPLOY_RELAY_BEARER_ENTRY` | With the url | Name of the vault entry that holds the bearer for that agent, never the bearer. Set both or neither. The unit gets it as `WATCHWIRE_RELAY_BEARER_ENTRY`. |
| `WATCHWIRE_DEPLOY_PROBE_HOSTS` | No | Comma list of hosts an `http_probe` watch may reach. The unit gets it as `WATCHWIRE_PROBE_HOSTS`. Empty allows none, and `watch_sources` then lists `http_probe` as unavailable. |
| `WATCHWIRE_DEPLOY_MCP_URLS` | No | Comma list of `name=url`, for MCP servers at their own address. The unit gets it as `WATCHWIRE_MCP_URLS`. |
| `WATCHWIRE_DEPLOY_HOSTS` | Yes | Comma list of the node names the service serves. |
| `WATCHWIRE_DEPLOY_SENDER` | Yes | The `session@host` each wake is sent from. |
| `WATCHWIRE_DEPLOY_OWNER` | Yes | The session agents are told to ask when something is not set up. |
| `WATCHWIRE_DEPLOY_PORT` | No | `8791`. Digits only. |
| `WATCHWIRE_DEPLOY_PARENT` | No | Your home directory. The app directory is `<parent>/watchwire-mcp`. |
| `WATCHWIRE_DEPLOY_PYTHON` | No | `.virtualenvs/main/bin/python3`, relative to the service host's home directory. |
| `WATCHWIRE_DEPLOY_STATE_DIR` | No | `.watchwire-mcp`, relative to the service host's home directory. |

Run it from a checkout, naming the commit you reviewed:

```bash
cd <app-checkout>
git status --short deploy/
WATCHWIRE_DEPLOY_HOST=<ssh-destination> WATCHWIRE_DEPLOY_PUBLIC_HOST=<service-host> \
  WATCHWIRE_DEPLOY_HOSTS=<node>,<node> WATCHWIRE_DEPLOY_SENDER=watchwire-relay@<service-node> WATCHWIRE_DEPLOY_OWNER=<session> \
  deploy/deploy.sh --expect <sha>
```

- `git status --short deploy/` must print nothing. Deploy refuses when `deploy/` differs from the commit (proof: `deploy/deploy.sh` local step).
- `<sha>` is a hex commit id of 7 to 40 digits. A ref such as `HEAD` is refused, and deploy refuses unless `HEAD` is that commit (proof: `deploy/deploy.sh` lines that check `EXPECT`).
- **Success signal:** the last two lines read `watchwire-mcp-http.service runs commit <sha> (watchwire-mcp 0.5.16) on 127.0.0.1:8791.` and `Enabled at boot: <state>.` (the version is read from `pyproject.toml`, proof: `deploy/deploy.sh` step "done"). Each probe prints a line before it passes.

What deploy does, in order (proof: `deploy/deploy.sh` header and steps):

1. Ships only when the unit is not installed, or is installed and `inactive` or `failed`. A unit that is active at this commit is probed and not shipped again.
2. Backs up the store with keep 7 before it replaces an earlier archive.
3. Ships the committed tree into `~/watchwire-mcp`. It refuses a directory it did not create. It renames an old tree aside and never deletes it.
4. Renders the unit into `~/.config/systemd/user/watchwire-mcp-http.service`, runs `systemctl --user daemon-reload`, and starts the unit. It does not enable it. It also renders `watchwire-logrotate.service` and `watchwire-logrotate.timer`. After the server passed its probes it runs `systemctl --user enable --now watchwire-logrotate.timer`, which checks the log hourly and rotates it at 10 MiB or more (5 rotated files, 14 days). A timer that will not start never stops the server from starting: deploy reports it and exits 1 with the server running.
5. Probes: the MCP initialize names `watchwire-mcp` at the version in `pyproject.toml`; the unit is active and running with MainPID and NRestarts 0, held for 10 s; the MainPID carries `WATCHWIRE_PORT`; the only listener is `127.0.0.1:<port>`; the state directory holds the database, the log names the starting port, and `watchwire-logrotate.timer` reads `active`.

If a server probe fails after the start, deploy stops the unit so nothing half-checked keeps running (proof: `deploy/deploy.sh` `on_fail`). The timer probe is the one exception: it runs last, and when it fails the server stays running.

Refusals you may meet:

- `REFUSED: <unit> is active at commit <old>, not <sha>. Stop it first; deploy never replaces code under a live server.` Stop the unit, then deploy: `systemctl --user stop watchwire-mcp-http.service`.
- `REFUSED: ~/watchwire-mcp exists with content not from a previous archive`. Deploy will not replace a directory it did not create. Move it aside by hand, then rerun.
- `REFUSED: <unit> is installed=<x> is-active=<state>; deploy ships only when it is not installed, inactive or failed`. The unit is activating, deactivating or reloading. Wait, then rerun.

## Install the pusher on macOS

1. Check out this app on the node. Note its absolute path as `<app>`.
2. Copy `pusher/pusher.example.json` to a private file outside the repo, such as `~/.config/watchwire-push/pusher.json`. Set these keys (proof: `pusher/watch_push.py` `load_config`):
   - `node`: a non-empty string. Use a name in `WATCHWIRE_HOSTS`. The service refuses any other node name (proof: `server.py` `watch_report`).
   - `url`: the service's full MCP address, such as `https://<service-host>/mcp`, or `http://127.0.0.1:8791/mcp` on the service host. The pusher adds its host to `NO_PROXY` (proof: `pusher/watch_push.py` `allow_direct_mcp_host`).
   - `interval`: optional, default 60 seconds.
   - `bad_checks`: optional, default 2.
   - `unread_checks`: optional, default 5. Cycles in a row a check may stay unread before it reads false.
   
   Do not add a `checks` key. The pusher refuses a config that holds one, because the check list comes from the service (proof: `watch_push.py` `load_config`, `checks now come from the service`).
3. Run the dry run. It makes no network call and runs the local `tmux` and `ps` checks:

   ```bash
   cd <app>
   python3 pusher/watch_push.py --config ~/.config/watchwire-push/pusher.json --once --dry-run --checks pusher/checks.example.json
   ```

   **Success signal:** one line per check, `name true`, `name false`, `name unread` or `name held`, and exit code 0. `held` is a probe that exited 3. The values depend on the node: a `false` line means that session or file is not there, not that the dry run failed.

4. Without `WATCHWIRE_ADMIN_TOKEN` in the pusher's environment, confirm the vault setting. The setting `default_entry` must name the entry that holds the `mcp-admin-token` value (see Prerequisites). Do not paste the value into an agent session.
5. Write the launchd plist. Copy `pusher/watchwire-push.plist.example` to `~/Library/LaunchAgents/<label>.plist` and replace every placeholder:

   | Key | Placeholder | Replace with |
   |---|---|---|
   | `Label` | `com.example.watchwire-push` | A unique label for this node, such as `com.<your-domain>.watchwire-push`. |
   | `ProgramArguments`, item 1 | `<python-path>` | The absolute path to the python3 that runs the pusher. |
   | `ProgramArguments`, item 2 | `<script-path>` | The absolute path to `<app>/pusher/watch_push.py`. |
   | `ProgramArguments`, item 4 | `<config-path>` | The absolute path to the config file from step 2. |
   | `EnvironmentVariables` `PATH` | `<directory-holding-tmux>:/usr/bin:/bin` | The directory that holds `tmux`, from `command -v tmux`, first. |
   | `StandardOutPath` | `<stdout-log-path>` | A log file outside the repo. |
   | `StandardErrorPath` | `<stderr-log-path>` | A log file outside the repo. The pusher's log lines go to stderr. |

   The plist sets `RunAtLoad` true, `KeepAlive` true and `ProcessType` `Interactive` (proof: the plist example). Keep `ProcessType`: without it launchd runs the pusher and its probes at a lower priority than an app, and on a busy Mac a probe can run past its 10 second limit and read as unread. A config error makes the pusher exit with code 2 at once. `KeepAlive` then makes launchd start it again, so a bad config shows as repeated starts. Read the stderr log for the `config error:` line (proof: `watch_push.py` `main`).

6. Load it. It is standard launchd usage:

   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist
   launchctl print gui/$(id -u)/<label>
   ```

   **Success signal:** the stderr log gains a `cycle node=<node> ... pushed=True` line about every `interval` seconds. Without `check_cache` the first push is empty: the service's answer brings the check list, so the checks run from the second cycle on. With `check_cache` set, a restart runs the saved list from its first cycle, and the log shows `loaded <n> cached checks` (proof: `watch_push.py` `new_state`, `load_cached_checks`, `run_cycle`).

7. Rotate the pusher's two logs. Copy `pusher/watchwire-push-rotate.plist.example` to `~/Library/LaunchAgents/com.example.watchwire-push-rotate.plist`, replace `<python-path>`, `<rotate-script-path>` (the `deploy/rotate_log.py` in the app directory), `<stdout-log-path>` and `<stderr-log-path>` (the same two files as step 5), set the label, then run `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.watchwire-push-rotate.plist`. It runs every 3600 seconds with the same 10 MiB, 5-file and 14-day settings.

   **Success signal:** `launchctl print gui/$(id -u)/com.example.watchwire-push-rotate` shows `last exit code = 0`, and a `.rotate.lock` file stands beside each log. A pusher whose stderr log is a file of 20 MiB or more logs `log not rotated: this log is <n> bytes, check the watchwire-push-rotate job` once (proof: `watch_push.py` `warn_unrotated_log`).

## Install the pusher on a Linux node

Run the pusher as a systemd user unit, from its own directory `~/watchwire-push-app-<sha12>`: a `git archive` of `pusher` and `watchwire_mcp` at the commit, with a `.deployed-sha` marker. Build it from a clone:

```bash
sha=$(git rev-parse --short=12 HEAD)
mkdir ~/watchwire-push-app-$sha
git archive HEAD pusher watchwire_mcp deploy/rotate_log.py | tar -x -C ~/watchwire-push-app-$sha
echo $sha > ~/watchwire-push-app-$sha/.deployed-sha
```

Upgrading the pusher this way never stops the service.

1. Write the config outside the app directory, such as `~/.config/watchwire-push/pusher.json`, with the keys from the macOS steps. On the service host itself, set `url` to the service's own loopback, `http://127.0.0.1:<port>/mcp`, since some hosts cannot reach their own public address. Put the node's probes in `probes`, each an argv whose program is an absolute path. Set `check_cache`, such as `~/.local/state/watchwire-push/checks.json`, so a reboot runs the checks from the first cycle.
2. Run the dry run, as in the macOS steps. Each line reads `name true`, `name false`, `name unread` or `name held`.
3. Copy `pusher/watchwire-push.service.example` to `~/.config/systemd/user/watchwire-push.service`. Replace every placeholder: `<python-path>`, `<script-path>` (the absolute path to `pusher/watch_push.py`), `<config-path>` and `<log-path>`.
   With no vault, give the pusher the service's admin token: write the line `WATCHWIRE_ADMIN_TOKEN=<token>` to a file of its own with mode 600, such as `~/.config/watchwire-push/env`, and add `EnvironmentFile=%h/.config/watchwire-push/env` under `[Service]`.
4. Run `systemctl --user daemon-reload`, then `systemctl --user enable --now watchwire-push.service`. Run `loginctl enable-linger` once, so systemd starts your user units at boot and not only when you log in.
5. Rotate the pusher's log. Copy `pusher/watchwire-push-rotate.service.example` to `~/.config/systemd/user/watchwire-push-rotate.service` and `pusher/watchwire-push-rotate.timer.example` to `~/.config/systemd/user/watchwire-push-rotate.timer`. In the service, replace `<python-path>`, `<rotate-script-path>` (the `deploy/rotate_log.py` in the app directory) and `<log-path>` (the same file as step 3). Then run `systemctl --user daemon-reload` and `systemctl --user enable --now watchwire-push-rotate.timer`. It rotates hourly with the same 10 MiB, 5-file and 14-day settings.

**Success signal:** the log gains a `cycle node=<node> ... pushed=True` line about every `interval` seconds. The service's `reports` row for the node then carries the check names. `systemctl --user list-timers watchwire-push-rotate.timer` shows the next rotation run, and after `systemctl --user start watchwire-push-rotate.service` the file `<log-path>.rotate.lock` stands beside the log. A pusher whose log is a file of 20 MiB or more logs `log not rotated: this log is <n> bytes, check the watchwire-push-rotate job` once (proof: `watch_push.py` `warn_unrotated_log`).

To upgrade the pusher: archive the new commit into a new `~/watchwire-push-app-<sha12>`, point the unit's `ExecStart` and the rotation service's script path at it, then run `systemctl --user daemon-reload` and `systemctl --user restart watchwire-push.service`. With `check_cache` set, the first cycle after the restart runs the saved list.

## Run the service as a container

The root `Dockerfile` builds an image with the service, the pusher and `gh`. It runs as user 1000. It holds no `az`, so `azure` watches are not available in it.

1. Build it: `docker build -t watchwire-mcp .`
2. Make a directory for the store that user 1000 can write, such as `./state`.
3. Put each secret in a file of its own, owned by user 1000 with mode 600: `secrets/admin_token` and `secrets/relay_bearer`. Make each with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`. Each must be at least 32 characters, and they must differ. Keep them out of git.
4. Write `compose.yaml`:

   ```yaml
   services:
     watchwire-mcp:
       image: watchwire-mcp
       restart: unless-stopped
       stop_grace_period: 40s
       network_mode: host
       environment:
         WATCHWIRE_HOSTS: laptop-1,agents-1
         WATCHWIRE_SENDER: watchwire@watch-1
         WATCHWIRE_AGENT_URL: http://127.0.0.1:8792
         WATCHWIRE_DB: /data/watchwire.db
       volumes:
         - ./state:/data
       secrets:
         - source: admin_token
           target: WATCHWIRE_ADMIN_TOKEN
         - source: relay_bearer
           target: WATCHWIRE_RELAY_BEARER
   secrets:
     admin_token:
       file: ./secrets/admin_token
     relay_bearer:
       file: ./secrets/relay_bearer
   ```

5. Start a delivery agent on port 8792 of the same host. Without one the service runs and no wake arrives. `examples/wake_receiver.py` will do for a test, started with the same relay bearer in `WATCHWIRE_RELAY_BEARER`. The call it must answer is in [architecture.md](architecture.md#delivering-a-wake).
6. Start the service: `docker compose up -d`.

**Success signal:** `docker compose logs` holds `watchwire-mcp starting port=8791`, and `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8791/mcp` prints `406` on mcp 1.x or `405` on mcp 2.x.

`network_mode: host` lets the service reach a delivery agent on the host's loopback, and keeps its own port on loopback. The secret names must be the setting names, because the service reads `/run/secrets/<setting>` (proof: `watchwire_mcp/config.py` `load_secret_files`). For `github` watches add a third secret with the target `GH_TOKEN`.

`stop_grace_period` lets a stop finish. The service gives open requests 5 seconds, then gives the poller up to 30 seconds to end its round (proof: `watchwire_mcp/server.py` `STOP_REQUESTS_SECONDS` and `STOP_POLLER_SECONDS`). The runtime's own default is 10 seconds, after which it kills the process.

`deploy/compose.example.yaml` is a fuller example, with a health check, a server list and a bearer for one server. Every host name in it is made up, so copy the shape and put in your own values.

The health check runs `python -m watchwire_mcp.health` in the container. It exits 1 when `/mcp` does not answer `405` or `406`, and when the poll loop has not moved for 300 seconds, and it prints which one failed. The loop touches `<WATCHWIRE_DB>.beat` after each good round and after each wake it sends (proof: `watchwire_mcp/health.py`, `watchwire_mcp/poller.py` `Poller.run`). An image older than 0.5.13 has no such module, so a roll back needs the older health check too.

A stuck loop can send no wake, so nobody would be told. When the loop has not moved for 900 seconds the service writes one error line that names the age and ends itself with exit code 70 (proof: `watchwire_mcp/health.py` `end_if_stuck`). Give the container `restart: unless-stopped`, or the unit `Restart=on-failure`, so it starts again. Without a restart policy it stays down. A round that fails counts as a move, so a network fault turns the check red and never ends the service.

The container's log is not rotated by `rotate_log.py`. `deploy/compose.example.yaml` caps it with the runtime's `json-file` driver: `max-size` `10m`, `max-file` `5` and `compress` `true`.

## Let other machines reach the service

The service listens on loopback, so a pusher or an agent on another machine needs a way in. Put a TLS reverse proxy in front of `127.0.0.1:8791`, and set `WATCHWIRE_PUBLIC_HOST` to the name clients use. The service refuses a `Host` header it does not know, and that setting adds the name (proof: `watchwire_mcp/config.py` `public_host`). In the `deploy/deploy.sh` unit it comes from `WATCHWIRE_DEPLOY_PUBLIC_HOST`. In these documents this proxy is called the ingress.

Forward the `Authorization` header unchanged. How an agent connects is in the [README](../README.md#use-it-from-an-agent).

**Success signal:** `curl -s -o /dev/null -w '%{http_code}' https://<service-host>/mcp` prints `406` on mcp 1.x or `405` on mcp 2.x from the other machine.

## Upgrade

- **Service:** stop the unit, then deploy the new commit. Deploy refuses while the unit runs another commit. The store is backed up first, and the previous tree is kept at `~/watchwire-mcp.prev-<sha12>-<time>` (proof: `deploy/deploy.sh` steps 2 and 3).
- **Container:** build the new image, then run `docker compose up -d` again. The store is in `./state` and outlives the container. Copy it first if you may want to go back.
- **Pusher on Linux:** see the end of [its section](#install-the-pusher-on-a-linux-node).
- **Pusher on macOS:** pull this checkout on the node, then restart the agent: `launchctl kickstart -k gui/$(id -u)/<label>`. Code and config are read at start (proof: `watch_push.py` `main`).

## Uninstall

- **Pusher:** `launchctl bootout gui/$(id -u)/<label>`, then delete the plist.  The service then sends a stale wake for each process watch that had seen the node's report as fresh, since no report arrives (proof: `adapters/process.py` `diff`).
- **Pusher on Linux:** `systemctl --user disable --now watchwire-push.service`, then delete the unit file and the app directory.
- **Container:** `docker compose down`. The store stays in `./state` until you delete it.
- **Service:** `systemctl --user stop watchwire-mcp-http.service`. Deploy never enables the unit, so no `disable` step is needed unless you enabled it.  Deploy never deletes the state directory, and removing it is your decision (proof: `deploy/deploy.sh` header, "Nothing is ever deleted there").

## Configurable hosts and paths

An `azure` watch needs the `az` CLI on the service host, signed in as an identity that may read what the checks name. The service runs `az` from its `PATH`, or the file `WATCHWIRE_AZ_BIN` names; without one, `watch_sources` lists `azure` as unavailable. Sign `az` in yourself first.

An `mcp` watch calls only the mounts `WATCHWIRE_MCP_SERVERS` names, as a comma list, each at the MCP base (`WATCHWIRE_MCP_BASE`, or `https://` and `WATCHWIRE_PUBLIC_HOST`). A server with an address of its own goes in `WATCHWIRE_MCP_URLS`, as `name=https://<host>/mcp` pairs; an entry there also serves the source that reads through that name, such as `kb` through `kb-mcp`. The service sends its admin bearer to each, so name only servers you run. A server with a bearer of its own goes in the secret `WATCHWIRE_MCP_BEARERS` as `name=<bearer>` pairs, or in a secret file `/run/secrets/WATCHWIRE_MCP_BEARER.<server>` that holds only the bearer, and gets that one instead. Set `WATCHWIRE_OWNER` to the session agents should ask when something is not wired. The deploy script sets both from `WATCHWIRE_DEPLOY_MCP_URLS` and `WATCHWIRE_DEPLOY_OWNER`; a container sets them in its compose file. Unset, `watch_sources` lists `mcp` as unavailable.

The code names no site. `WATCHWIRE_HOSTS` and `WATCHWIRE_SENDER` say which site an instance serves, and the service refuses to start without them. `WATCHWIRE_ISAAC_ROOT`, `WATCHWIRE_BIND` and `WATCHWIRE_ADMIN_TOKEN` are optional; [the settings table](reference.md#settings) lists each with its default. The systemd unit does not set `WATCHWIRE_ADMIN_TOKEN`. The service reads `WATCHWIRE_ADMIN_TOKEN`, `WATCHWIRE_RELAY_BEARER` and `WATCHWIRE_PROBE_BASIC_AUTH` once at start and removes them from its environment, so `gh` and any other subprocess never inherit them, though when they come from the environment, the start-time block in `/proc/<pid>/environ` still holds them. A container that gets them as files under `/run/secrets` does not have them in that block.

Update this when:

- `deploy/deploy.sh` changes its environment variables, its refusals or its probes.
- `deploy/watchwire-mcp.service` changes its tokens, unit settings or log path.
- `pyproject.toml` changes the version or the dependencies.
- `pusher/watchwire-push.plist.example` changes a key or placeholder.
- `pusher/pusher.example.json` changes its keys.
- `watchwire_mcp/mcpcall.py` changes how the bearer entry is read.
- `watchwire_mcp/server.py` changes `admin_token` or the store path.
