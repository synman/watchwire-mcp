#!/usr/bin/env bash
# Deploy watchwire-mcp to the VM that serves it over HTTP. Run from a checkout of the app, naming the commit
# that was reviewed:
#
#     deploy/deploy.sh --expect <sha>
#
# <sha> is a hex commit id (7 to 40 digits), never a ref such as HEAD or a
# branch. It refuses unless HEAD is that commit, so what ships is the reviewed
# commit, not whatever HEAD is when it runs.
#
# Settings come from the environment only; none is written in this repository:
#   WATCHWIRE_DEPLOY_HOST        ssh destination of the serving VM (required)
#   WATCHWIRE_DEPLOY_PORT        the loopback port the unit serves on (default 8791; digits only)
#   WATCHWIRE_DEPLOY_PARENT      directory under the remote HOME that holds the app directory (default: HOME itself)
#   WATCHWIRE_DEPLOY_PYTHON      python3 under the remote HOME that runs the server (default .virtualenvs/main/bin/python3)
#   WATCHWIRE_DEPLOY_STATE_DIR   state directory under the remote HOME (default .watchwire-mcp)
#   WATCHWIRE_DEPLOY_PUBLIC_HOST hostname the ingress serves the service at, no scheme or port (required)
#   WATCHWIRE_DEPLOY_MCP_SERVERS comma list of MCP mount names an mcp watch may call (default empty: none)
#   WATCHWIRE_DEPLOY_MCP_URLS    comma list of name=url for MCP servers at their own address (default empty: none)
#   WATCHWIRE_DEPLOY_AGENT_TAGS comma list of agent chat tags with no hyphen (default empty: none)
#   WATCHWIRE_DEPLOY_TIMER_FLOOR shortest repeat a timer may have, such as 4h (default empty: none)
#   WATCHWIRE_DEPLOY_AGENT_URL   base url of the agent that delivers each wake (default empty: isaac's node_whisper)
#   WATCHWIRE_DEPLOY_RELAY_BEARER_ENTRY  vault entry that holds the bearer for that agent (required with the url)
#   WATCHWIRE_DEPLOY_PROBE_HOSTS comma list of hosts an http_probe watch may reach (default empty: none)
#   WATCHWIRE_DEPLOY_HOSTS       comma list of the node names the service serves (required)
#   WATCHWIRE_DEPLOY_SENDER      session@host each wake is sent from (required)
#   WATCHWIRE_DEPLOY_OWNER       the session agents are told to ask when something is not set up (required)
#
# The app directory on the VM is ~/watchwire-mcp unless WATCHWIRE_DEPLOY_PARENT names a parent.
#
# What it does, in order, printing each step before it runs and stopping on the
# first failure:
#   1. Decides from the unit's state whether to ship. It ships only when
#      `systemctl --user is-active` answers exactly inactive or failed, with the
#      unit installed or not installed (`systemctl --user cat` failing with "No
#      files found for"). Active at this same commit: nothing ships and the unit is probed
#      again. Anything else refuses: active at another commit, activating,
#      deactivating, reloading, an empty or unknown answer, a bus error.
#   2. When an existing deploy (an archive of an earlier commit) is replaced, backs up
#      the store first (Store.backup, keep 7). A failed backup stops the deploy.
#   3. Ships the COMMITTED app subtree (git archive, never the working tree) to the app
#      directory on the VM. It refuses when that dir holds anything that is not a previous
#      archive from this script (the .deployed-sha marker, verified file by file against that
#      commit). Nothing is ever deleted there: an existing dir is renamed aside to
#      watchwire-mcp.prev-<old sha12>-<time> in the same step that puts the new tree in place.
#   4. Renders deploy/watchwire-mcp.service (its @APP_DIR@, @PYTHON@, @STATE_DIR@, @PORT@, @PUBLIC_HOST@ and @MCP_SERVERS@ tokens) into
#      ~/.config/systemd/user/watchwire-mcp-http.service, daemon-reloads and STARTS it. It does
#      not enable it: enabling at boot is the operator's own step. The same step renders
#      deploy/watchwire-logrotate.service and .timer (same tokens) into ~/.config/systemd/user/,
#      daemon-reloads and, after the server passed its probes, runs `systemctl --user enable --now watchwire-logrotate.timer`, which
#      rotates the log hourly (deploy/rotate_log.py) and survives reboots.
#   5. Probes: an MCP initialize to http://127.0.0.1:<port>/mcp naming watchwire-mcp at the
#      version in pyproject.toml at that commit (retried while the server comes up); then
#      `systemctl --user show` ActiveState, SubState, MainPID, NRestarts and ExecMainStatus,
#      which must read active, running, a MainPID, 0 and 0, and read the same MainPID and
#      NRestarts 0 again after STABLE_SECONDS; the MainPID's environment (WATCHWIRE_PORT);
#      the listening socket; the state directory holds the database and the log says it started.
#      A property it cannot read fails the probe, never passes it.
#
# The journal is not read: a deploy user may not be able to read its own user journal, so the
# unit writes its log to the state directory, and the state probe reads that log.
#
# Effects beyond this unit, disclosed: `systemctl --user daemon-reload` is
# manager-wide. It re-reads every unit file of the user's systemd manager. It restarts nothing, but a unit file
# edited on disk and not yet reloaded takes effect at that unit's next start from then on.
# `enable --now watchwire-logrotate.timer` turns on hourly log rotation at every boot. It rotates
# and truncates ~/.watchwire-mcp/watchwire-mcp.log in place; it never restarts the server.
#
# Idempotent: a rerun at the same commit while the unit runs ships nothing,
# and only probes. A different commit while the unit
# runs is refused: stop the unit first; this script never replaces code under a live server.
#
# Every remote step goes through ssh to the configured host.
set -euo pipefail

REMOTE="${WATCHWIRE_DEPLOY_HOST:-}"
[[ -n "$REMOTE" ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_HOST is not set"; exit 2; }
PORT="${WATCHWIRE_DEPLOY_PORT:-8791}"
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_PORT is not a port number"; exit 2; }
PUBLIC_HOST="${WATCHWIRE_DEPLOY_PUBLIC_HOST:-}"
[[ -n "$PUBLIC_HOST" ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_PUBLIC_HOST is not set"; exit 2; }
[[ "$PUBLIC_HOST" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_PUBLIC_HOST is not a hostname"; exit 2; }
MCP_SERVERS="${WATCHWIRE_DEPLOY_MCP_SERVERS:-}"
[[ "$MCP_SERVERS" =~ ^[A-Za-z0-9_.,-]*$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_MCP_SERVERS is not a comma list of mount names"; exit 2; }
MCP_URLS="${WATCHWIRE_DEPLOY_MCP_URLS:-}"
[[ "$MCP_URLS" =~ ^[A-Za-z0-9_.,:/=-]*$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_MCP_URLS is not a comma list of name=url"; exit 2; }
AGENT_TAGS="${WATCHWIRE_DEPLOY_AGENT_TAGS:-}"
[[ "$AGENT_TAGS" =~ ^[A-Za-z0-9_.,-]*$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_AGENT_TAGS is not a comma list of tags"; exit 2; }
TIMER_FLOOR="${WATCHWIRE_DEPLOY_TIMER_FLOOR:-}"
[[ "$TIMER_FLOOR" =~ ^([1-9][0-9]{0,8}[smhd])?$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_TIMER_FLOOR is not a length of time such as 4h"; exit 2; }
[[ -z "$TIMER_FLOOR" ]] || { case "$TIMER_FLOOR" in *s) unit=1 ;; *m) unit=60 ;; *h) unit=3600 ;; *) unit=86400 ;; esac; (( ${TIMER_FLOOR%?} * unit <= 366 * 86400 )); } || { echo "REFUSED: WATCHWIRE_DEPLOY_TIMER_FLOOR must be at most 366 days"; exit 2; }
PROBE_HOSTS="${WATCHWIRE_DEPLOY_PROBE_HOSTS:-}"
[[ "$PROBE_HOSTS" =~ ^[A-Za-z0-9.,-]*$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_PROBE_HOSTS is not a comma list of hosts"; exit 2; }
HOSTS="${WATCHWIRE_DEPLOY_HOSTS:-}"
[[ "$HOSTS" =~ ^[A-Za-z0-9.-]+(,[A-Za-z0-9.-]+)*$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_HOSTS is not a comma list of node names"; exit 2; }
SENDER="${WATCHWIRE_DEPLOY_SENDER:-}"
[[ "$SENDER" =~ ^[A-Za-z0-9_.-]+@[A-Za-z0-9.-]+$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_SENDER is not session@host"; exit 2; }
OWNER="${WATCHWIRE_DEPLOY_OWNER:-}"
[[ "$OWNER" =~ ^[A-Za-z0-9_.@-]+$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_OWNER is not a session name"; exit 2; }
AGENT_URL="${WATCHWIRE_DEPLOY_AGENT_URL:-}"
[[ "$AGENT_URL" =~ ^(https://[A-Za-z0-9.-]+(:[0-9]+)?|http://(localhost|127(\.[0-9]{1,3}){3})(:[0-9]+)?)?$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_AGENT_URL is not https and a host, or http and a loopback host, with no path"; exit 2; }
RELAY_BEARER_ENTRY="${WATCHWIRE_DEPLOY_RELAY_BEARER_ENTRY:-}"
[[ "$RELAY_BEARER_ENTRY" =~ ^[A-Za-z0-9_.-]*$ ]] || { echo "REFUSED: WATCHWIRE_DEPLOY_RELAY_BEARER_ENTRY is not a vault entry name"; exit 2; }
[[ -n "$AGENT_URL" && -n "$RELAY_BEARER_ENTRY" || -z "$AGENT_URL$RELAY_BEARER_ENTRY" ]] || { echo "REFUSED: set WATCHWIRE_DEPLOY_AGENT_URL and WATCHWIRE_DEPLOY_RELAY_BEARER_ENTRY together, or neither"; exit 2; }
UNIT=watchwire-mcp-http.service
UNIT_FILE=watchwire-mcp.service
STABLE_SECONDS=10
REMOTE_PARENT="${WATCHWIRE_DEPLOY_PARENT:-}"          # relative to the VM user's HOME; empty means HOME itself
REMOTE_APP="${REMOTE_PARENT:+$REMOTE_PARENT/}watchwire-mcp"
REMOTE_PY="${WATCHWIRE_DEPLOY_PYTHON:-.virtualenvs/main/bin/python3}"
REMOTE_STATE="${WATCHWIRE_DEPLOY_STATE_DIR:-.watchwire-mcp}"
MARKER=.deployed-sha

APP="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
TOP="$(git -C "$APP" rev-parse --show-toplevel)"     # archive and ls-tree limit themselves to the current directory's prefix, so they run from the top
PREFIX="$(git -C "$APP" rev-parse --show-prefix)"    # the app's path in its git repo, ends in a slash
TREE_OF() { printf '%s:%s' "$1" "$PREFIX"; }

usage() { echo "usage: deploy/deploy.sh --expect <sha of the reviewed commit>"; }
EXPECT=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --expect) [[ -n "${2:-}" ]] || { usage; exit 2; }; EXPECT="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown argument: $1"; usage; exit 2 ;;
    esac
done
[[ -n "$EXPECT" ]] || { echo "REFUSED: --expect <sha> is required: name the commit that was reviewed"; usage; exit 2; }
# A hex commit id, never a ref: HEAD, @ or a branch name always resolves to HEAD
# and would turn the check into a no-op.
[[ "$EXPECT" =~ ^[0-9a-f]{7,40}$ ]] || { echo "REFUSED: --expect takes a commit sha (7 to 40 hex digits), not '$EXPECT'"; usage; exit 2; }

step() { printf '\n==> %s\n' "$*"; }
remote() {  # remote <bash script> [args...]: runs the script in bash on the VM, from $HOME
    local script="$1"; shift
    printf '    ssh %s bash -s -- %s\n' "$REMOTE" "$*" >&2
    ssh -o BatchMode=yes "$REMOTE" bash -s -- "$@" <<<"set -euo pipefail; cd \"\$HOME\"; $script"
}

# props <unit> <key>...: one line, the keys' values in order, from
# `systemctl --user show`. A failed call, a missing key or an empty value
# fails: an unreadable property is never read as a pass.
PROPS_FN='props() {
    local unit="$1" k v out vals=""; shift
    local args=(); for k in "$@"; do args+=(-p "$k"); done
    out=$(systemctl --user show "$unit" "${args[@]}") || { echo "systemctl --user show $unit failed" >&2; return 1; }
    for k in "$@"; do
        v=$(sed -n "s/^$k=//p" <<<"$out")
        [ -n "$v" ] || { echo "systemctl --user show $unit: no $k in: $out" >&2; return 1; }
        vals="$vals$v "
    done
    echo "${vals% }"
}
'

step "local: the commit to deploy is the one named by --expect"
SHA="$(git -C "$APP" rev-parse --verify HEAD)"
WANT="$(git -C "$APP" rev-parse --verify --quiet "$EXPECT^{commit}")" \
    || { echo "REFUSED: --expect $EXPECT names no commit in this checkout"; exit 1; }
[[ "$WANT" == "$SHA" ]] || { echo "REFUSED: HEAD is $SHA, --expect names $WANT"; exit 1; }
VERSION="$(git -C "$APP" show "$(TREE_OF "$SHA")pyproject.toml" | sed -n 's/^version = "\(.*\)"$/\1/p')"
[[ -n "$VERSION" ]] || { echo "no version in $SHA:pyproject.toml"; exit 1; }
git -C "$APP" cat-file -e "$(TREE_OF "$SHA")deploy/$UNIT_FILE"
# The script that runs must be the reviewed one: refuse a deploy/ that differs from the commit.
git -C "$APP" diff --quiet "$SHA" -- deploy/ \
    || { echo "REFUSED: deploy/ in the working tree differs from $SHA; commit it and pass the new sha"; exit 1; }
echo "    HEAD $SHA, server version $VERSION"

step "remote: the shared venv imports what the server needs (read only)"
remote '"$HOME/$1" -c "import mcp, uvicorn, starlette, pydantic, yaml, importlib.metadata as m; print(\"    imports ok, mcp \" + m.version(\"mcp\"))"' "$REMOTE_PY"

step "remote: is $UNIT installed, what is-active says, and which commit is deployed"
STATE="$(remote 'unit="$1"; app="$2"
if out=$(systemctl --user cat "$unit" 2>&1); then installed=yes
elif grep -q "No files found for" <<<"$out"; then installed=no
else printf "    systemctl --user cat: %s\n" "$out" >&2; installed=error; fi
state=$(systemctl --user is-active "$unit" 2>/dev/null) && rc=0 || rc=$?
deployed=$(cat "$app/'"$MARKER"'" 2>/dev/null || true)
echo "$installed ${state:-empty} ${deployed:-none} $rc"' "$UNIT" "$REMOTE_APP" | tail -n 1)"
read -r INSTALLED ACTIVE DEPLOYED ACTIVE_RC STATE_EXTRA <<<"$STATE"
[[ -n "${ACTIVE_RC:-}" && -z "${STATE_EXTRA:-}" ]] || { echo "REFUSED: unreadable state answer: '$STATE'"; exit 1; }
echo "    installed $INSTALLED, is-active $ACTIVE (exit $ACTIVE_RC), deployed commit $DEPLOYED"
case "$INSTALLED/$ACTIVE" in
    yes/inactive|yes/failed|no/inactive|no/failed)
        SKIP_SHIP=no ;;
    yes/active)
        if [[ "$DEPLOYED" != "$SHA" ]]; then
            echo "REFUSED: $UNIT is active at commit $DEPLOYED, not $SHA. Stop it first; deploy never replaces code under a live server."
            exit 1
        fi
        SKIP_SHIP=yes
        echo "    already running this commit: nothing to ship" ;;
    *)
        echo "REFUSED: $UNIT is installed=$INSTALLED is-active=$ACTIVE; deploy ships only when it is not installed, inactive or failed"
        exit 1 ;;
esac

if [[ "$SKIP_SHIP" == "no" ]]; then
    step "remote: is ~/$REMOTE_APP absent, empty, or a previous archive from this script"
    KIND="$(remote 'd="$1"
if [ ! -e "$d" ]; then echo absent
elif [ -d "$d" ] && [ -z "$(ls -A "$d")" ]; then echo empty
elif [ -f "$d/'"$MARKER"'" ]; then echo "archive $(cat "$d/'"$MARKER"'")"
else echo foreign; fi' "$REMOTE_APP" | tail -n 1)"
    echo "    $KIND"
    case "$KIND" in
        absent|empty) ;;
        "archive "*)
            OLD="${KIND#archive }"
            git -C "$APP" cat-file -e "$OLD^{commit}" 2>/dev/null \
                || { echo "REFUSED: ~/$REMOTE_APP claims commit $OLD, which this checkout does not have"; exit 1; }
            step "remote: ~/$REMOTE_APP is exactly commit $OLD: same files, same blob hashes (marker and __pycache__ aside)"
            # Paths go to hash-object absolute: inside a git work tree (the VM's
            # parent checkout is one) it resolves stdin paths from the
            # repo's top, not the current dir, so every relative path fails.
            DIFF="$(diff <(git -C "$TOP" ls-tree -r "$(TREE_OF "$OLD")" | awk -F'\t' '{split($1, m, " "); print m[3] " " $2}' | LC_ALL=C sort -k2) \
                <(remote 'cd "$1" && list=$(mktemp); trap "rm -f $list" EXIT
find . -type f ! -path "./'"$MARKER"'" ! -path "*/__pycache__/*" | sed "s|^\./||" | LC_ALL=C sort > "$list"
paste -d " " <(sed "s|^|$PWD/|" "$list" | git hash-object --no-filters --stdin-paths) "$list"' "$REMOTE_APP" | LC_ALL=C sort -k2) || true)"
            [[ -z "$DIFF" ]] || { echo "REFUSED: ~/$REMOTE_APP differs from commit $OLD (< commit, > VM):"; echo "$DIFF"; exit 1; }
            echo "    identical"
            ;;
        *)
            echo "REFUSED: ~/$REMOTE_APP exists with content not from a previous archive"
            exit 1
            ;;
    esac

    if [[ "$KIND" == "archive "* ]]; then
        step "remote: back up the store (keep 7)"
        remote 'app="$1"; py="$2"; state="$3"
if [ -e "$HOME/$state/watchwire.db" ]; then
    cd "$HOME/$app" && "$HOME/$py" -c "import sys; from watchwire_mcp.store import Store; print(Store(sys.argv[1]).backup(sys.argv[2]))" "$HOME/$state/watchwire.db" "$HOME/$state/backups"
else
    echo "    no database yet: nothing to back up"
fi' "$REMOTE_APP" "$REMOTE_PY" "$REMOTE_STATE"
    fi

    if [[ "$KIND" != "archive $SHA" ]]; then
        step "remote: unpack $SHA into a staging dir, then put it in place"
        STAGING="$(remote 'mktemp -d "${1:+$1/}.watchwire-mcp.staging.XXXXXX"' "$REMOTE_PARENT" | tail -n 1)"
        echo "    staging $STAGING"
        printf '    git archive %s | ssh %s tar -xf - -C %s\n' "$(TREE_OF "$SHA")" "$REMOTE" "$STAGING"
        git -C "$TOP" archive --format=tar "$(TREE_OF "$SHA")" | ssh -o BatchMode=yes "$REMOTE" "tar -xf - -C '$STAGING'"
        remote '[ -f "$1/pyproject.toml" ] || { echo "the archive unpacked no pyproject.toml into $1"; exit 1; }
printf "%s\n" "$2" > "$1/'"$MARKER"'"
if [ -e "$3" ]; then
    old=$(cat "$3/'"$MARKER"'" 2>/dev/null || echo none)
    aside="$3.prev-${old:0:12}-$(date +%Y%m%d%H%M%S)"
    mv -- "$3" "$aside"   # renamed, never deleted: whatever is in it survives
    echo "    previous tree kept at ~/$aside"
fi
mv -- "$1" "$3"
echo "    ~/$3 now at $(cat "$3/'"$MARKER"'")"' "$STAGING" "$SHA" "$REMOTE_APP"
    else
        echo "    ~/$REMOTE_APP already holds $SHA"
    fi
fi

# render_unit <template> <installed name>: renders deploy/<template> from ~/$REMOTE_APP with the same
# sed tokens for every unit, into ~/.config/systemd/user/<installed name>.
render_unit() {
    local tmpl="$1" inst="$2"
    remote 'mkdir -p .config/systemd/user "$5"
sed -e "s|@APP_DIR@|%h/$1|g" -e "s|@PYTHON@|%h/$4|g" -e "s|@STATE_DIR@|%h/$5|g" -e "s|@PORT@|$6|g" -e "s|@PUBLIC_HOST@|$7|g" -e "s|@HOSTS@|$8|g" -e "s|@SENDER@|$9|g" -e "s|@OWNER@|${10}|g" -e "s|@MCP_SERVERS@|${11#servers:}|g" -e "s|@MCP_URLS@|${12#urls:}|g" -e "s|@PROBE_HOSTS@|${13#probes:}|g" -e "s|@AGENT_TAGS@|${14#tags:}|g" -e "s|@TIMER_FLOOR@|${15#floor:}|g" -e "s|@AGENT_URL@|${16#agent:}|g" -e "s|@RELAY_BEARER_ENTRY@|${17#entry:}|g" "$1/deploy/$2" > ".config/systemd/user/$3.new"
chmod 0644 ".config/systemd/user/$3.new"
mv ".config/systemd/user/$3.new" ".config/systemd/user/$3"
sha256sum ".config/systemd/user/$3"' "$REMOTE_APP" "$tmpl" "$inst" "$REMOTE_PY" "$REMOTE_STATE" "$PORT" "$PUBLIC_HOST" "$HOSTS" "$SENDER" "$OWNER" "servers:$MCP_SERVERS" "urls:$MCP_URLS" "probes:$PROBE_HOSTS" "tags:$AGENT_TAGS" "floor:$TIMER_FLOOR" "agent:$AGENT_URL" "entry:$RELAY_BEARER_ENTRY"  # ssh drops an empty argument, so each optional value carries a prefix
}

step "remote: install the unit file and the log rotation service and timer from ~/$REMOTE_APP into ~/.config/systemd/user/"
render_unit "$UNIT_FILE" "$UNIT"
render_unit watchwire-logrotate.service watchwire-logrotate.service
render_unit watchwire-logrotate.timer watchwire-logrotate.timer

step "remote: systemctl --user daemon-reload"
remote 'systemctl --user daemon-reload'

step "remote: systemctl --user start $UNIT (not enable)"
# From here on, a failed probe must never leave the new unit running unannounced:
# stop it. Clients register it and guests depend on it, so a failed probe is loud.
on_fail() {  # runs only while the trap is set, so never on success; $? is 0 here after an unbound-variable abort, so it is not read
    echo
    echo "FAILED after start: stopping $UNIT so nothing half-checked keeps running"
    remote 'systemctl --user stop "$1"; systemctl --user is-active "$1" || true' "$UNIT" || echo "    could not stop $UNIT: stop it by hand"
}
trap on_fail EXIT
remote 'systemctl --user start "$1"' "$UNIT"

step "probe: MCP initialize at http://127.0.0.1:$PORT/mcp names watchwire-mcp $VERSION (waits up to 60 s for it to answer)"
remote '"$HOME/$1" - "$2" "$3" <<"PY"
import json, sys, time, urllib.error, urllib.request
port, want = sys.argv[1], sys.argv[2]
body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "deploy-probe", "version": "0"}}}).encode()
req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=body, method="POST",
                             headers={"Content-Type": "application/json",
                                      "Accept": "application/json, text/event-stream"})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback, never the proxy
deadline = time.time() + 60
while True:
    try:
        text = opener.open(req, timeout=20).read().decode()
        break
    except urllib.error.HTTPError as e:  # it answered, and said no: not a slow start
        sys.exit(f"initialize answered HTTP {e.code}")
    except OSError as e:  # not listening yet
        if time.time() > deadline:
            sys.exit(f"no answer on 127.0.0.1:{port} within 60 s: {e}")
        time.sleep(1)
msg = next(json.loads(l.removeprefix("data:").strip()) for l in text.splitlines()
           if l.removeprefix("data:").strip().startswith("{"))
info = msg["result"]["serverInfo"]
print(f"    serverInfo: {info}")
if info.get("name") != "watchwire-mcp" or info.get("version") != want:
    sys.exit(f"expected watchwire-mcp {want}")
PY' "$REMOTE_PY" "$PORT" "$VERSION"

step "probe: active and running, MainPID and NRestarts 0 held for $STABLE_SECONDS s (systemctl --user show)"
MAINPID="$(remote "$PROPS_FN"'unit="$1"; wait="$2"
check() {
    vals=$(props "$unit" ActiveState SubState MainPID NRestarts ExecMainStatus)
    read -r A S P R X <<<"$vals"
    echo "    $1: ActiveState=$A SubState=$S MainPID=$P NRestarts=$R ExecMainStatus=$X" >&2
    [ "$A" = active ] && [ "$S" = running ] || { echo "    not active and running" >&2; exit 1; }
    [[ "$P" =~ ^[1-9][0-9]*$ ]] || { echo "    no MainPID" >&2; exit 1; }
    [ "$R" = 0 ] || { echo "    the unit has restarted $R times" >&2; exit 1; }
    [ "$X" = 0 ] || { echo "    ExecMainStatus $X" >&2; exit 1; }
}
check now
first="$P"
sleep "$wait"
check "after ${wait}s"
[ "$P" = "$first" ] || { echo "    MainPID changed from $first to $P" >&2; exit 1; }
echo "$P"' "$UNIT" "$STABLE_SECONDS" | tail -n 1)"
echo "    held: MainPID $MAINPID, NRestarts 0"

step "probe: MainPID $MAINPID carries the unit's environment (WATCHWIRE_PORT=$PORT)"
remote 'pid="$1"; port="$2"
env=$(tr "\0" "\n" < "/proc/$pid/environ")
grep -qxF -- "WATCHWIRE_PORT=$port" <<<"$env" || { echo "MainPID $pid lacks WATCHWIRE_PORT=$port"; exit 1; }
echo "    MainPID $pid: WATCHWIRE_PORT=$port"' "$MAINPID" "$PORT"

step "probe: listening on 127.0.0.1:$PORT only, by MainPID $MAINPID"
remote 'listen=$(ss -Htln "sport = :$1" | awk "{print \$4}" | sort -u | tr "\n" " ")
echo "    listening: $listen"
[ "$listen" = "127.0.0.1:$1 " ] || { echo "expected 127.0.0.1:$1 only"; exit 1; }
ss -Htlnp "sport = :$1" | grep -q "pid=$2," || { echo "the listener on :$1 is not MainPID $2"; exit 1; }' "$PORT" "$MAINPID"

step "probe: the state directory holds the database and the log said it started"
remote 'port="$1"; state="$2"
test -s "$HOME/$state/watchwire.db" || { echo "no database at ~/$state/watchwire.db"; exit 1; }
log="$HOME/$state/watchwire-mcp.log"
# A rotation between the start and this probe empties the log, so the newest rotated file is read too.
{ tail -n 200 "$log"; if [ -f "$log.1.gz" ]; then gzip -dc "$log.1.gz" | tail -n 200; fi; } \
    | grep -q "watchwire-mcp starting port=$port" \
    || { echo "~/$state/watchwire-mcp.log and its newest rotated file have no starting-port=$port line in their last 200"; exit 1; }
echo "    database present; log shows watchwire-mcp starting port=$port"' "$PORT" "$REMOTE_STATE"

trap - EXIT

# The log job never stands between a deploy and a running server: it is enabled only after the server
# passed every probe, and a failure here is reported by the probe below with the server left running.
step "remote: enable and start the hourly log rotation timer"
remote 'systemctl --user enable --now watchwire-logrotate.timer' || echo "    could not enable watchwire-logrotate.timer"

step "probe: watchwire-logrotate.timer is active, so the log rotates"
remote 'state=$(systemctl --user is-active watchwire-logrotate.timer || true)
echo "    watchwire-logrotate.timer: $state"
[ "$state" = active ] || { echo "watchwire-logrotate.timer is not active: the log would never rotate"; exit 1; }'

step "done"
[[ "$SKIP_SHIP" == "yes" ]] && echo "    (nothing shipped: the commit below is what ~/$REMOTE_APP/$MARKER says)"
echo "    $UNIT runs commit $SHA (watchwire-mcp $VERSION) on 127.0.0.1:$PORT."
echo "    Enabled at boot: $(remote "systemctl --user is-enabled $UNIT || true" 2>/dev/null)."
