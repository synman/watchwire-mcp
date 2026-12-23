# watchwire-mcp

Hosted watch service. One systemd MCP service polls watches and wakes each owner by an S2 task whisper.
Setup and a quick start are in `README.md`; how it fits together is in `docs/architecture.md`; every tool, source and setting is in `docs/reference.md`.

## Layout

- `watchwire_mcp/`: the server, store, poller, wake and one adapter module per source.
- `pusher/watch_push.py`: the process pusher. It runs a node's checks and reports them with `watch_report`.
- `deploy/deploy.sh` and `deploy/watchwire-mcp.service`: deploy script and systemd user unit.
- `docs/`: architecture, reference, operators guide, install guide, troubleshooting, glossary, the process-watch SOP, the diagram and the teardown page.
- `examples/wake_receiver.py`: a small delivery agent for the quick start.
- `tests/`: the suite. `tests/test_docs.py` ties the documents to the code.

## Test

From the repo root, with the main venv: `python -m pytest -q tests`. Run it before every commit.
It runs parallel by default (`pyproject.toml` addopts) with a 120 s per-test timeout; the `test` extra lists pytest-xdist and pytest-timeout.
Where pytest-xdist is absent, add `-o addopts=""`. Use `-n 0` for a serial timing probe.

## Deploy

1. Stop the unit on the service host first. Deploy refuses to replace code under a live server.
2. Run `WATCHWIRE_DEPLOY_HOST=<ssh dest> WATCHWIRE_DEPLOY_PUBLIC_HOST=<public host> WATCHWIRE_DEPLOY_HOSTS=<nodes> WATCHWIRE_DEPLOY_SENDER=<session@host> WATCHWIRE_DEPLOY_OWNER=<session> bash deploy/deploy.sh --expect <full sha>`.
3. It ships the committed tree by `git archive`, backs up the store and probes.

Deploys and every change on a live host need the maintainer's word.
Host names live in the unit file on the host, never here.

## Credentials

By name only. Every call needs the `mcp-admin-token` bearer.
Never print, log or commit a value.

## Invariants

- No host, node or site name in `watchwire_mcp/` or `pusher/`: every site value is a setting, and a gap is reported by the setup it needs. `tests/test_config.py` checks it.
- No real organization, person, host, ticket or live id anywhere in tree or history. Test data is made up, never copied from a live answer. `tests/test_config.py` checks the tree against `~/.config/watchwire-mcp/private-names`, an optional file of patterns kept outside the repository.
- The documents stand on their own: a reader with no isaac, no vault and none of our hosts can follow them. `tests/test_docs.py` checks links, counts and quoted texts.
