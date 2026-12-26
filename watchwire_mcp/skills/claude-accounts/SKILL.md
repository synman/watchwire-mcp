---
name: claude-accounts
description: How to watch the Claude accounts a node rotates with claude-swap, and how to act on those wakes. Load before adding an account watch and when one wakes you.
---

# Watching Claude accounts

## When to load this skill

- Load it before you add a watch on a node's Claude accounts.
- Load it when a wake names one of the account checks below.
- The watching skill holds the process watch rules and the rules for every wake.
- It covers a node that runs claude-swap, the "cswap" account switcher. Its engine moves the node from one account to the next as each fills.

## Rules that hold every time

- The engine alone switches accounts. A watch reads. It never switches.
- Never switch on a clock. The engine polls an account about a minute after its window resets, then goes back by itself.
- A hand switch is the operator's call. Ask for it only when the engine is down.
- Read accounts one way: "cswap list --json". It is a documented answer and holds no token.
- Never read the switcher's account list file or its credentials folder. Never run its add, login or export commands.
- Never run the switcher's own service status or service install command. It can raise an admin password box on the operator's screen. Read the engine's state from the system's service manager.
- Name an account by its number. Put no email and no organisation name in a check name, in `instructions` or in a reply.

## What to watch

One `process` watch on the node holds every check. Two kinds watch the engine. The `probe` kind watches the accounts.

| Wake you want | Check |
|---|---|
| The engine died | `process`, with `match` set to the engine's command line |
| The engine stopped polling | `heartbeat_file` on the usage cache file the engine rewrites at each poll |
| The node left its main account | a `probe` that runs on-account |
| The main account has room again and the engine has not gone back | a `probe` that runs return-on-time |
| No account has room | a `probe` that runs `capacity` |
| A login is about to end, or usage cannot be read | a `probe` that runs `healthy` |
| The account in use will run out before its weekly reset | a `probe` that runs will-last |

Pick only the wakes you will act on. A node that leaves its main account at the line is the engine working.

## The account probes

The script is `pusher/probes/account_probes.py`. It needs Python 3.10 or newer and the `cswap` command. Each run prints one reason line. That line names accounts by number only.

Every account probe on a node shares one reading. The first run of a cycle makes it: one "cswap list --json" and one "cswap config list --json", inside 8 seconds in all. It keeps the reading, without names, in a small private file. Runs in the next 45 seconds read that file and start no `cswap`. So ten probes cost the switcher two starts a minute, not twenty. A failed reading is kept the same way: one bad read fails every probe of that cycle and costs one start.

- on-account N: healthy while account N is the active one.
- `ready` N: healthy while account N is enabled, has fresh usage and is ready, whichever account is active. A disabled account reads unhealthy, and its reason line says it is disabled.
- return-on-time N MINUTES STATE_PATH: unhealthy once account N has read ready for over MINUTES and is still not active. It keeps one small stamp file at STATE_PATH. A disabled account N reads healthy: the engine never returns to it.
- `capacity`: healthy while at least one enabled account with fresh usage is ready. A disabled account is never counted as room.
- `healthy` DAYS: unhealthy when an enabled account's usage status is not ok, or its login ends within DAYS, or no account is enabled. A disabled account is not judged until it is enabled again.
- will-last, with an optional window name: unhealthy when the active account's weekly window is set to run out before it resets. With a name, it reads that per-model window instead.

Ready means the usage status is ok and every window the engine counts is under its line. The windows are the 5 hour one, the weekly one, and each per-model weekly window the engine's model setting names. An account the switcher holds out of rotation is disabled. The engine skips it, so the probes never read it as ready.

The probes read the lines and the model setting from the engine's own settings. An account with its own switch-away point is judged against that point, as the engine does. Four options override them:

- "--line" sets the 5 hour line for every account, over any account's own point. It sets the weekly line too when the engine has none of its own. "--weekly-line" sets the line for every weekly window.
- "--models" names the per-model windows to count. Give "all" for every one.
- "--max-age" sets how old a usage reading may be, in seconds. The default is 1800.

Three more options shape the read itself:

- "--cache" names the shared file. The default is "~/.cache/watchwire-push/accounts.json". Every probe on the node must use the same one.
- "--cache-age" sets how long a reading is shared, in seconds. The default is 45. Keep it under the pusher's interval. 0 reads `cswap` on every run.
- "--failed-read-ok" covers one failure: the switcher gave no reading. The probe then exits 3, the reason line ends "not judged", and the check keeps its last value. Use it on return-on-time, so that check wakes only for its own finding. An account that is not listed, stale usage and a stamp that cannot be written still exit 2. Keep a `capacity` check on the same node without it, or a dead switcher wakes nobody. `healthy` reads no setting, so it is not that guard.

Exit 0 is healthy. Exit 1 is unhealthy. Exit 2 is a failed read or a bad argument. Exit 3 is not judged.

## One view of every node

- On each node, add an on-account probe and a `ready` probe for every account number.
- Give each node one watch that holds those checks. Name the checks alike on every node, such as acct-1-active and acct-1-ready.
- `watch_now` on a node's watch is the view: its up list and its down list. An active check that is up is the account in use. A ready check that is up has room. A disabled account's ready check is down.
- `watch_list` for the owner finds each node's watch. One instance shows only the nodes it serves.
- The view holds no number. Percentages stay on the node: read them there.
- These checks wake on every flip, so own the view only if those wakes are worth a turn. Say in `instructions` that a flip needs no action.

## Set it up

1. On the node, add each probe to the `probes` map in the pusher config. Each entry is a name and an argv. The program is an absolute path.
2. Restart the pusher. It reads its config only at start.
3. Run each argv by hand once. Read the exit code and the reason line.
4. Preview the watch with `watch_add` and no `confirmed`. Then add it with `confirmed` true.
5. Say in `instructions` what the owner should read first.

A `probes` entry, with made-up paths:

```json
{"accounts-return": ["/usr/bin/python3", "/opt/watchwire-mcp/pusher/probes/account_probes.py",
                     "return-on-time", "2", "5", "/home/pusher/.cache/watchwire-push/accounts-return.json"]}
```

A watch target for it:

```json
{"node": "node-a", "checks": [
  {"name": "accounts-engine", "kind": "process", "match": "the engine's command line"},
  {"name": "accounts-return", "kind": "probe", "probe": "accounts-return"}]}
```

Give return-on-time 5 minutes or more. The engine rests between switches, and a shorter wait wakes you for that rest. Keep its stamp file in a folder only the pusher's user can write, never a shared one.

## When a wake arrives

A probe check wakes with "Process CHECK down on NODE", and later "Process CHECK up again on NODE". "Check CHECK could not be read on NODE" means the probe gave no reading for 5 cycles: fix the read. A word in capitals, such as CHECK or NODE, stands for a value. Run the argv by hand before anything else. Exit 2 means the read failed: fix the read, not the accounts.

- on-account down: the node is on another account. That is normal while the main one is full.
- return-on-time down: the main account has room and the node is not on it. Read the reason line, then the engine's log. Tell the operator what you read. Do not switch.
- `capacity` down: the reason line reads "no enabled account is ready". Each enabled account is at a line or has a usage status that is not ok, or none is enabled. Tell the operator. No agent can add room.
- `healthy` down: the reason line names the account number. A login that is ending needs the operator to sign in again.
- will-last down: the account in use will not reach its reset. Tell the operator before the work stops.
- The engine's `process` check down: the engine is not running. This is the one case where a hand switch may be asked for.
- "Node NODE report stale": the pusher or the node is down, so every account check is blind.

## Traps

- A failed read is not a down. While a probe exits 2 the pusher holds the check at its last value, and shows false only after 5 unread cycles in a row. So a dead switcher wakes you about 5 cycles later than a real finding. Exit 3 is held with no limit, so a check that was down stays down through it. A hand run tells a failed read from an unhealthy probe.
- Ready means under the line. The engine may still hold: it rests after a switch, and it will not move for a small gain. That hold is not a fault.
- A disabled account never has room, however low its usage reads. Run "cswap list --json" by hand to see which rows say disabled.
- A window that has reset has no row at all. The probes read a missing row as ready.
- A probe must end within the pusher's run limit of 10 seconds, or that cycle is unread. The script gives one whole reading 8 seconds, the wait for another probe's reading included, and then reports a failed read, so a slow switcher shows as exit 2 on a hand run.
- Many probes do not mean many reads, but many nodes do. Each node's probes start the switcher four times a cycle. Add account checks you will act on, not every one you can.
- A wake reaches only the watch's owner. An owner on the same node may have no account left to run on. Own the `capacity` watch from a session on another node, or say in `instructions` that the operator must be told.
- The stamp file for return-on-time holds one time and nothing else. Delete it only to start the wait again.
- The reading is shared for 45 seconds. A hand run just after a switch can still name the old account. Wait a minute, or add "--cache-age 0" to the hand run.
- Over SSH on a Mac the login keychain is locked to that session, so a hand run of "cswap list" or of a probe can say the keychain is unavailable. That is the view from SSH, not a fault of the switcher. Run the probe in the node's own login session. A pusher started at login is not hit.
