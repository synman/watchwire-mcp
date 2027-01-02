"""MCP server for watchwire-mcp: nine watch tools behind the mcp-admin-token bearer."""

import asyncio
import contextvars
import importlib.metadata
import functools
import hashlib
import hmac
import inspect
import json
import logging
import os
import re
import secrets
import signal
import sys
import threading
import time
import unicodedata
from contextlib import nullcontext

from watchwire_mcp import availability, config, reading, sdk
from watchwire_mcp.adapters import process, servicenow, timer
from watchwire_mcp.checks import MAX_CHECKS, definition, validate_checks
from watchwire_mcp.store import SOURCES, Store, expiry

# An explicit name: run as `python -m watchwire_mcp.server` the module is __main__, outside the package the switch moves.
log = logging.getLogger("watchwire_mcp.server")
# One process-wide lock: two overlapping watch_add calls for process targets must not define one check two ways.
PROCESS_ADD_LOCK = threading.Lock()


def node_error():
    return "node must be " + config.hosts_text()


def owner_help():
    return "session@host, where host is " + config.hosts_text()


OWNER_HELP = owner_help()


# source -> (required target keys, optional target keys)
SOURCE_FIELDS = {
    "aem_pipeline": (("program", "pipeline"), ()),
    "akamai_activation": (("property", "network"), ()),
    "azure": (("check", "az", "predicate"), ("interval",)),
    "chat": (("id",), ("match", "text_chars", "max_messages", "include_system", "flags",
                       "operator_ids", "poll_seconds", "agent_posts", "skip_openings")),
    "crashlytics": (("project", "app"), ()),
    "github": (("repo",), ("events", "interval", "issue", "kind", "pr", "skip_actors")),
    "http_probe": (("url", "when"), ("auth", "interval", "json_path", "pattern")),
    "jira": (("key",), ()),
    "kb": (("topic",), ("condition", "quiet_after")),
    "mail": (("query",), ("mailbox", "subject")),
    "mcp": (("server", "tool", "predicate"), ("arguments", "select", "starts_with", "interval")),
    "presence": (("chat_id", "guest"), ()),
    "process": (("node", "checks"), ("stale_after",)),
    "servicenow": (("table", "sys_id"), ("fields",)),
    "smoke_pack": (("pack",), ()),
    "snow_approvals": ((), ("type",)),
    "stash": (("project", "repo", "pr"), ()),
    "timer": ((), ("after", "at", "every", "hold_unanswered", "reset_by")),
    "venafi_certificate": (("query", "id"), ("warn_days",)),
}

# source -> what an owner wants to be woken on, in the words they would use
USE_FOR = {
    "aem_pipeline": "an AEM pipeline run changes state",
    "akamai_activation": "an Akamai property activation changes state",
    "azure": "an Azure value appears, changes or crosses a number, read with az",
    "chat": "someone posts in a Teams chat",
    "crashlytics": "a Firebase app's crash issues change",
    "github": "a GitHub pull request, issue or release moves, or a repository gets a new issue, pull request, comment or release",
    "http_probe": "a value in a web response crosses a limit, or the page goes away",
    "jira": "a Jira issue gets a comment, a status or an assignee",
    "kb": "a knowledge topic is written, edited or removed, such as an answer another session will store; "
          "or, with condition, a regex over its body turns true or false; or, with quiet_after, it has gone "
          "quiet for that many seconds with condition still false",
    "mail": "a message matching a search arrives",
    "mcp": "a read-only tool's answer on an allowed server appears, changes or crosses a number",
    "presence": "a guest leaves or rejoins a meeting",
    "process": "on a node: a process or session dies, a log line matches, a file changes or goes stale, "
               "or a number in the newest JSON file goes above a limit, such as a slower test suite",
    "servicenow": "a ServiceNow record changes",
    "smoke_pack": "a smoke pack's result changes",
    "snow_approvals": "your pending ServiceNow approvals change",
    "stash": "a Stash pull request gets activity",
    "timer": "time passes: once after a delay or at a clock time, or on a repeat; use it in place of /loop, because it outlives your session",
    "venafi_certificate": "a certificate changes or nears expiry",
}


def use_for(source):
    """What wakes you, and for a timer the shortest repeat when this service sets one."""
    floor = config.timer_floor() if source == "timer" else None
    return USE_FOR[source] + ("; the shortest repeat here is %s" % floor if floor else "")


def no_fit():
    """What to do when no source fits, so the gap reaches the owner instead of becoming a private poller."""
    return ("Nothing fits, or it is not set up here yet? You are welcome to ask: tell %s what should wake you "
            "and where it can be read, before you write a poller, cron or script." % config.owner_contact())


def _check_mcp_read_only(target):
    """Raise ValueError unless the target's server answers and lists its tool as read-only."""
    from watchwire_mcp.adapters import mcp as mcp_source
    try:
        mcp_source.check_read_only(mcp_source.default_call, target)
    except ValueError:
        raise
    except Exception as exc:
        code = getattr(exc, "code", None)  # an HTTPError's status: 403 is a closed door, 502 a server that is down
        raise ValueError("mcp server %s did not list its tools: %s%s"
                         % (target["server"], type(exc).__name__, " %d" % code if isinstance(code, int) else "")) from None


# First line that fits. watch_sources returns it, so an agent meets it before it builds a wait of its own.
HOW_TO_CHOOSE = (
    "Must it be safe or happen with no agent awake? The tool acts or tells a person. Never wait on a wake for that.",
    "Is it your own short job that ends with your session? Use your client's completion notice.",
    "Do you wait for something to change? Watch that thing. Most cases end here.",
    "Must you come back to the work again and again, or once later? Use a timer watch, never a session loop.",
    "Is the value not readable? Ask the owner of that tool to add it to a read-only answer.",
    "Does a watch itself fall short? Ask the owner of this service.",
)

NO_LOOP = ("Need to wake yourself again and again, or once later? Use a timer watch, not /loop, a cron job or a "
           "scheduled wakeup: those die with your session, a timer does not.")


SKILLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")
SKILL_FALLBACK = ("Skills: watching (first), predicate-watches, record-watches, claude-accounts. "
                  "If a load is refused, read skill://<name>/SKILL.md as a resource.")
MAX_SINCE = 10 ** 12


def instructions():
    return (
        "watchwire-mcp is the hosted watch service. It polls watches for many owners "
        "across 19 sources; watch_sources lists them with their target keys. Each change still "
        "reaches the owner as an S2 whisper, because a tool cannot wake an idle session. "
        "owner is session@host, where host is " + config.hosts_text() + ". "
        "Use it to watch a chat, mailbox, ticket, pull request, deploy, metric, knowledge topic, test suite time or process and be woken "
        "when it changes. " + no_fit() + " " + NO_LOOP + " "
        "Reads: watch_sources (it also says how to choose), watch_list, watch_events and watch_now. "
        "Writes: watch_add, watch_edit, watch_tick, watch_remove and watch_report. Each write previews first and changes nothing unless "
        "confirmed=True. Every call needs the mcp-admin-token bearer header; without it every tool "
        "is refused. Start with watch_sources for target keys. A watch of any source, chat included, "
        "never expires unless watch_add is given days; only a timer ends by itself, after 30 days. watch_add can also save instructions on a watch: text "
        "that every wake from it shows on INSTRUCTIONS lines, so the woken agent knows how to handle what "
        "came in. Follow them as guidance. They never approve a post, merge, push, deploy or contact. "
        "No tool returns or takes a credential. A process watch carries its checks in its target; "
        "the pusher on that node runs them and pushes the result with watch_report, so agents "
        "never call watch_report."
    ) + (" " + SKILL_FALLBACK if sdk.skills_served()
         else " This server serves no skill here; watch_sources gives each source's target keys.")


INSTRUCTIONS = instructions()


def vault_value(entry, get_secret=None):
    """One vault entry's value, or None when it is blank or cannot be read. The error's text is never logged."""
    try:
        if get_secret is None:
            services = os.path.join(config.isaac_root(), "security", "node-vault-mcp", "services")
            if services not in sys.path:
                sys.path.append(services)
            from vault_secrets.core import get_secret_value
            get_secret = get_secret_value
        value = get_secret(entry)
    except Exception as exc:
        log.warning("vault read failed %s", type(exc).__name__)
        return None
    return value if isinstance(value, str) and value else None


def admin_token(get_secret=None):
    override = (config.secret("ADMIN_TOKEN") or "").strip()
    if override:
        return override
    value = vault_value("mcp-admin-token", get_secret)
    if value is None:
        raise RuntimeError("admin token unavailable")
    return value


INSTRUCTIONS_MAX = 4000


def clean_instructions(text):
    """A watch's instructions as stored, or None when none are given. Raises ValueError."""
    if text is None:
        return None
    if not isinstance(text, str):
        raise ValueError("instructions must be text")
    text = "\n".join(text.splitlines()).strip()
    if not text:
        raise ValueError("instructions must not be empty; omit them for a watch without any")
    if len(text) > INSTRUCTIONS_MAX:
        raise ValueError("instructions are %d characters, at most %d; put a long procedure in a skill "
                         "or a knowledge topic and name it here" % (len(text), INSTRUCTIONS_MAX))
    if any(unicodedata.category(ch) == "Cc" and ch not in "\n\t" for ch in text):
        raise ValueError("instructions must not hold control characters")
    return text


def public_watch(watch):
    shown = {key: value for key, value in watch.items() if key != "cursor"}
    if watch["source"] == "timer" and watch["cursor"]:
        shown["timer"] = timer.public(watch["cursor"])
    return shown


def off_loop(fn):
    """fn run on a worker thread, because it may wait for a source and the event loop serves every session."""
    @functools.wraps(fn)
    async def threaded(*args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    return threaded


def _ms(started):
    return int((time.monotonic() - started) * 1000)


def _tool_outcome(name, started, exc=None):
    ms = _ms(started)
    if exc is None:
        log.info("tool %s ok ms=%s", name, ms)
    else:
        # refusing() and the SDK wrap the original exception in ToolError; log the original's type.
        cause = exc
        while isinstance(cause, sdk.ToolError) and cause.__cause__ is not None:
            cause = cause.__cause__
        log.warning("tool %s failed error=%s ms=%s", name, type(cause).__name__, ms)


# The call in progress, as a list that logged_tool appends to once the call reaches its tool. log_tool_calls
# reads it: a call with no entry never reached a tool, so the wrapper writes its one outcome line.
_reached = contextvars.ContextVar("reached", default=None)


def _mark_reached():
    mark = _reached.get()
    if mark is not None:
        mark.append(True)


def log_tool_calls(mcp):
    """Writes the one outcome line of a call that never reached its tool: an unknown name, or an argument the SDK
    refuses before the tool runs. The name is logged only when it is a registered tool, else <unknown>."""
    original = mcp._tool_manager.call_tool

    async def logged(called, *args, **kwargs):
        name = called if called in sdk.registered_tools(mcp) else "<unknown>"
        mark = []
        token = _reached.set(mark)
        started = time.monotonic()
        try:
            return await original(called, *args, **kwargs)
        except Exception as exc:
            if not mark:
                _tool_outcome(name, started, exc)
            raise
        finally:
            _reached.reset(token)

    mcp._tool_manager.call_tool = logged


def logged_tool(fn):
    """Logs each call of the tool under it: a DEBUG line at the call, then an outcome line with the time taken.

    Stacked under @mcp.tool on every tool, so the line names the tool and never an argument. The level switch is
    checked first, so a flip applies to this call.
    """
    name = fn.__name__
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def call(*args, **kwargs):
            _mark_reached()
            config.check_log_switch()
            log.debug("tool %s call", name)
            started = time.monotonic()
            try:
                result = await fn(*args, **kwargs)
            except Exception as exc:
                _tool_outcome(name, started, exc)
                raise
            _tool_outcome(name, started)
            return result

        return call

    @functools.wraps(fn)
    def call(*args, **kwargs):
        _mark_reached()
        config.check_log_switch()
        log.debug("tool %s call", name)
        started = time.monotonic()
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            _tool_outcome(name, started, exc)
            raise
        _tool_outcome(name, started)
        return result

    return call


ONCE_TIMER = "a timer takes no once: use after or at for a single wake"


def _check_reset_by(target, owner, store):
    for name in target.get("reset_by") or ():
        try:
            held = store.get(name)
        except KeyError:
            raise ValueError("timer reset_by names no such watch: %s" % name) from None
        if held["owner"] != owner:
            raise ValueError("timer reset_by names another owner's watch: %s" % name)
        if held["source"] == "timer":
            raise ValueError("timer reset_by must name a watch that is not a timer: %s" % name)


def _check_process_target(target, store):
    if target["node"] not in config.HOSTS:
        raise ValueError(node_error())
    validate_checks(target["checks"])
    if "stale_after" in target:
        stale = target["stale_after"]
        if isinstance(stale, bool) or not isinstance(stale, (int, float)) or not stale > 0:
            raise ValueError("stale_after must be a positive number")
    held = {check["name"]: definition(check) for check in store.node_checks(target["node"])}
    for check in target["checks"]:
        if check["name"] in held and held[check["name"]] != definition(check):
            raise ValueError("check name %s on node %s is already defined differently"
                             % (check["name"], target["node"]))
    new_names = {check["name"] for check in target["checks"]} - set(held)
    if len(held) + len(new_names) > MAX_CHECKS:
        raise ValueError("node %s would hold more than %d check names across its watches"
                         % (target["node"], MAX_CHECKS))


# What the 403 layer takes from a caller with no valid bearer. It reads the body before the SDK app
# does, so the SDK's own cap never sees it. Every tool here needs the bearer and no call body is large.
# The web server's own access line holds the request's path and whole query, which a caller with no bearer
# chooses, so it is off. The service's own lines say which tool ran and what was refused.
UVICORN_LOGGING = {"log_level": "info", "access_log": False}
# A stop waits this long for open requests, then this long for the poller. The sum must stay under the host's
# own limit: 90 s for systemd, stop_grace_period for the container (deploy/compose.example.yaml).
STOP_REQUESTS_SECONDS = 5
STOP_POLLER_SECONDS = 30
TOKENLESS_MAX_BODY = 1024 * 1024
TOKENLESS_BODY_SECONDS = 30.0
DROPPED_BODY_SECONDS = 2.0  # how long EarlyAnswer reads on, once the answer to a body is decided
DROPPED_MAX_BODY = 8 * 1024 * 1024  # how much of it, none of it kept. Over the 4 MiB the SDK takes with a bearer
TOKENLESS_REPLY_SECONDS = 30.0  # for the reply to be fully sent, once the body is whole
# All such bodies the layer holds at one moment, over every connection. One caller can open many.
TOKENLESS_MAX_HELD = 8 * 1024 * 1024
BODY_TOO_LARGE = 413
TOO_MUCH_HELD = 503
TOKENLESS_RETRY_SECONDS = 5  # the Retry-After a 503 carries


class EarlyAnswer:
    """The outermost layer. It handles an answer that starts before the request body has ended.

    The layer below, the Host check, the router and the SDK all give such answers. Left open, that caller could go
    on sending for as long as it liked. Closed at once, the bytes still to come reset the connection and the client
    loses the answer. So the rest of the body is read and dropped first, up to DROPPED_MAX_BODY and
    DROPPED_BODY_SECONDS, and the connection closes only if some is still unread. No answer has to remember this."""

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        unread = b"transfer-encoding" in headers or headers.get(b"content-length", b"0") != b"0"

        async def watched_receive():
            nonlocal unread
            message = await receive()
            if message["type"] == "http.request" and not message.get("more_body", False):
                unread = False
            return message

        async def drop_the_rest():
            dropped = 0
            while unread and dropped <= DROPPED_MAX_BODY:
                message = await watched_receive()
                if message["type"] == "http.disconnect":
                    return
                dropped += len(message.get("body", b""))

        async def closing_send(message):
            if message["type"] == "http.response.start" and unread:
                try:
                    await asyncio.wait_for(drop_the_rest(), DROPPED_BODY_SECONDS)
                except asyncio.TimeoutError:
                    log.debug("rest of a request body not sent in time, connection closed")
                if unread:
                    kept = [pair for pair in message.get("headers", ()) if pair[0].lower() != b"connection"]
                    message = {**message, "headers": [*kept, (b"connection", b"close")]}
            await send(message)

        await self._app(scope, watched_receive, closing_send)


class AdminTokenGate:
    REFUSAL = "this tool requires the mcp-admin-token bearer header"

    def __init__(self, token_hash):
        self._token_hash = token_hash
        self.bearer_valid = contextvars.ContextVar("watchwire_bearer_valid", default=False)
        self.checks_performed = 0
        self.tokenless_held = 0  # bytes of tokenless bodies in memory now; changed only on the event loop

    def bearer_is_valid(self, header_value):
        if not header_value or not header_value.startswith("Bearer "):
            return False
        presented = header_value[len("Bearer "):].strip()
        if not presented:
            return False
        digest = hashlib.sha256(presented.encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, self._token_hash)

    def install(self, mcp):
        original = mcp._tool_manager.call_tool

        async def gated(name, *args, **kwargs):
            self.checks_performed += 1
            if not self.bearer_valid.get():
                raise sdk.ToolError(self.REFUSAL)
            return await original(name, *args, **kwargs)

        mcp._tool_manager.call_tool = gated

    def _tool_call(self, body):
        """The first tools/call in an MCP request body, or None. Every tool here is gated."""
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError) as exc:
            log.debug("%s skipped %s", "_tool_call", type(exc).__name__)
            return None
        for message in payload if isinstance(payload, list) else [payload]:
            if isinstance(message, dict) and message.get("method") == "tools/call":
                return message
        return None

    def _refusal(self, call_id):
        """The 403. It echoes only an id JSON-RPC allows, a string or an integer: json.loads also reads NaN,
        which has no JSON form, and that would turn the refusal into a 500. json.dumps escapes to ASCII, so an
        id holding half a character pair can be sent back."""
        from starlette.responses import Response

        echoed = call_id if type(call_id) in (str, int) else None
        body = {"jsonrpc": "2.0", "id": echoed, "error": {"code": -32001, "message": self.REFUSAL}}
        return Response(json.dumps(body), status_code=403, media_type="application/json")

    async def _capped_body(self, receive, held):
        """The whole request body, None when the client went away, BODY_TOO_LARGE once more than
        TOKENLESS_MAX_BODY bytes have arrived, or TOO_MUCH_HELD once all tokenless bodies together pass
        TOKENLESS_MAX_HELD. It stops reading there. held[0] is what this request added to the shared count."""
        chunks, taken = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            chunk = message.get("body", b"")
            taken += len(chunk)
            if taken > TOKENLESS_MAX_BODY:
                return BODY_TOO_LARGE
            if self.tokenless_held + len(chunk) > TOKENLESS_MAX_HELD:
                return TOO_MUCH_HELD
            self.tokenless_held += len(chunk)
            held[0] += len(chunk)
            chunks.append(chunk)
            if not message.get("more_body", False):
                return b"".join(chunks)

    async def _refuse_or_pass(self, app, scope, receive, send):
        """_answer_or_pass, with this request's share of the shared tokenless count given back at the end."""
        held = [0]
        try:
            await self._answer_or_pass(app, scope, receive, send, held)
        finally:
            self.tokenless_held -= held[0]

    async def _pass_capped(self, app, scope, receive, send):
        """Pass a request with no valid bearer on any other path or method, under the same three bounds:
        at most TOKENLESS_MAX_BODY bytes of body, TOKENLESS_BODY_SECONDS to send it, and its bytes added
        to the shared count until it ends. Past any bound the app is told the client went away, and this
        layer answers in its place: 413 past the size, 503 when the shared count is full, 408 past the body time,
        504 when the whole exchange ran out of time before any reply started.
        The app's own answer to that cut, and any error it raises on it, are dropped. The whole exchange,
        body and reply, must end within TOKENLESS_BODY_SECONDS plus TOKENLESS_REPLY_SECONDS."""
        from starlette.responses import Response

        taken = held = 0
        whole = stopped = started = False
        deadline = time.monotonic() + TOKENLESS_BODY_SECONDS
        gone = {"type": "http.disconnect"}
        answers = {"size": Response("Request body too large", status_code=413),
                   "held": Response("Too many requests without a bearer", status_code=503,
                                    headers={"Retry-After": str(TOKENLESS_RETRY_SECONDS)}),
                   "slow": Response("Request body not received in time", status_code=408),
                   "late": Response("Reply not ready in time", status_code=504)}

        def cut(why):
            nonlocal stopped
            if not stopped:
                log.warning("tokenless body cut off path_is_mcp=false why=%s", why)
            stopped = why
            return gone

        async def answered(message):
            nonlocal started
            if stopped and not started:
                return
            started = True
            await send(message)

        async def counted():
            nonlocal taken, held, whole
            if stopped:
                return gone
            if whole:
                return await receive()
            try:
                message = await asyncio.wait_for(receive(), max(deadline - time.monotonic(), 0))
            except asyncio.TimeoutError:
                return cut("slow")
            if message["type"] != "http.request":
                return message
            size = len(message.get("body", b""))
            taken += size
            if taken > TOKENLESS_MAX_BODY:
                return cut("size")
            if self.tokenless_held + size > TOKENLESS_MAX_HELD:
                return cut("held")
            self.tokenless_held += size
            held += size
            whole = not message.get("more_body", False)
            return message

        try:
            await asyncio.wait_for(app(scope, counted, answered), TOKENLESS_BODY_SECONDS + TOKENLESS_REPLY_SECONDS)
        except asyncio.TimeoutError:
            # A caller that never reads its reply would keep its share of the shared count for as long as it liked.
            log.warning("tokenless reply cut off path_is_mcp=false why=slow")
            stopped = stopped or "late"
        except Exception:
            if not stopped:
                raise
        finally:
            self.tokenless_held -= held
        if stopped and not started:
            await answers[stopped](scope, receive, send)

    async def _answer_or_pass(self, app, scope, receive, send, held):
        """Answer a tools/call that has no valid bearer with HTTP 403, and pass anything else on.

        A client that gets its headers from a helper command runs the helper again and retries
        only on an HTTP 401 or 403. A refusal raised inside the tool travels as HTTP 200, so that
        client would stay without its bearer. It is 403 with no WWW-Authenticate header, never 401:
        a 401 starts OAuth discovery and the helper never runs. The check in install() stays
        underneath, so a body that does not parse here is still refused at dispatch."""
        from starlette.responses import Response

        sent = dict(scope.get("headers") or [])
        declared = sent.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > TOKENLESS_MAX_BODY:
            body = BODY_TOO_LARGE  # refused on its stated length, with no byte read
        else:
            try:
                body = await asyncio.wait_for(self._capped_body(receive, held), TOKENLESS_BODY_SECONDS)
            except asyncio.TimeoutError:
                log.warning("tokenless body refused status=408")
                await Response("Request body not received in time", status_code=408)(scope, receive, send)
                return
        if body is None:
            return
        if body == BODY_TOO_LARGE:
            # A client reads its token again on a 403 only, so a bearer that did not verify gets that.
            stale = sent.get(b"authorization")
            log.warning("tokenless body refused status=%d", 403 if stale else 413)
            large = Response("Request body too large", status_code=413)
            await (self._refusal(None) if stale else large)(scope, receive, send)
            return
        if body == TOO_MUCH_HELD:
            log.warning("tokenless body refused status=503")
            again = {"Retry-After": str(TOKENLESS_RETRY_SECONDS)}
            await Response("Too many requests without a bearer", status_code=503, headers=again)(scope, receive, send)
            return
        call = self._tool_call(body)
        if call is not None:
            log.warning("tools/call refused status=403")
            await self._refusal(call.get("id"))(scope, receive, send)
            return
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        started = False

        async def tracked(message):
            nonlocal started
            started = True
            await send(message)

        try:
            await asyncio.wait_for(app(scope, replay, tracked), TOKENLESS_REPLY_SECONDS)
        except asyncio.TimeoutError:
            # A caller that never reads its reply would keep its share of the shared count for as long as it liked.
            log.warning("tokenless reply cut off path_is_mcp=true why=slow")
            if not started:
                # Every cut this layer makes before a response started gets this layer's own status.
                await Response("Reply not ready in time", status_code=504)(scope, receive, send)

    def middleware(self, app, mcp_path="/mcp"):
        async def wrapped(scope, receive, send):
            if scope["type"] != "http":
                await app(scope, receive, send)
                return
            header = None
            for key, value in scope.get("headers", []):
                if key == b"authorization":
                    header = value.decode("latin-1")
                    break
            valid = self.bearer_is_valid(header)
            token = self.bearer_valid.set(valid)
            try:
                if not valid and scope["method"] == "POST" and scope["path"] == mcp_path:
                    await self._refuse_or_pass(app, scope, receive, send)
                elif not valid:
                    await self._pass_capped(app, scope, receive, send)
                else:
                    await app(scope, receive, send)
            finally:
                self.bearer_valid.reset(token)

        return wrapped


def transport_security():
    from mcp.server.transport_security import TransportSecuritySettings

    allowed = config.allowed_hosts()
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed,
        allowed_origins=["https://" + h for h in allowed] + ["http://" + h for h in allowed],
    )


def build_server(store):
    from typing import Annotated

    from pydantic import Field

    mcp = sdk.make_server("watchwire-mcp", instructions(), config.VERSION, SKILLS_DIR)
    sdk.bind_transport_security(mcp, transport_security())

    @mcp.tool(name="watch_sources", annotations={"title": "Watch Sources", "readOnlyHint": True})
    @logged_tool
    def watch_sources() -> dict:
        """List the 19 watch sources, what each is for and the target keys it needs.

        The list holds only the sources this instance can serve; unavailable names each other source and why.
        WHEN to use: before watch_add, and before you start /loop, a cron job or a scheduled wakeup, or
        write a poller of your own. A timer watch does what /loop does and outlives your session.
        Sibling disambiguation: watch_list shows an owner's existing watches; this shows what
        each source accepts.
        Returns: count and sources, each with use_for (what wakes you) and its sorted required and
        optional target keys, unavailable, each source not set up here with its
        reason, needs, the setup that closes the gap, and ask, how to get it, mcp_servers, the servers an mcp watch is allowed to
        call, which is no proof that each one answers,
        how_to_choose, whose first line that fits says what to use, and no_fit, what to do when none fits.
        """
        from watchwire_mcp.adapters import mcp as mcp_source
        sources, unavailable = [], []
        for source in sorted(SOURCES):
            reason = availability.unavailable(source)
            if reason is not None:
                unavailable.append({"source": source, "use_for": use_for(source), "reason": reason,
                                    "needs": availability.needs(source),
                                    "ask": availability.invitation(source, reason)})
                continue
            required, optional = SOURCE_FIELDS[source]
            sources.append({"source": source, "use_for": use_for(source), "required": sorted(required),
                            "optional": sorted(optional)})
        return {"how_to_choose": list(HOW_TO_CHOOSE), "count": len(sources), "sources": sources, "unavailable": unavailable,
                "mcp_servers": sorted(mcp_source.servers()), "no_fit": no_fit()}

    @mcp.tool(name="watch_list", annotations={"title": "List Watches", "readOnlyHint": True})
    @logged_tool
    def watch_list(
        owner: Annotated[str, Field(description="Owner as " + owner_help())],
        state: Annotated[str, Field(description="active, closed, stopped or all; default active")] = "active",
        limit: Annotated[int, Field(description="Maximum watches to return, 1 to 200; default 50")] = 50,
    ) -> dict:
        """List one owner's watches, with the instructions saved on each, without their cursors.

        WHEN to use: to see what an owner is already watching, to find a watch id before
        watch_events or watch_remove, or to read back a watch's instructions and end time after
        watch_add.
        Sibling disambiguation: watch_events reads the events of one watch; this lists watches.
        Returns: count and watches. Each watch has id, source, target, owner, expires (epoch
        seconds, null for no expiry), closed, stopped (a reason, or null), created, last_event_at,
        once (true when it ends after its first wake) and instructions (null when none were saved). A timer also has timer: next_at (epoch
        seconds), ticks, quiet_run, waiting_for_answer, held and reason, and raised_from, its old repeat, if this service raised it
        to its shortest one. An empty list covers only this owner and
        state: ask with state all before you call a watch missing.
        """
        if not config.owner_host_ok(owner):
            raise ValueError(config.owner_refusal(owner))
        if not 1 <= limit <= 200:
            raise ValueError("limit must be 1 to 200")
        watches = store.list(owner, state, limit)
        return {"count": len(watches), "watches": [public_watch(w) for w in watches]}

    @mcp.tool(name="watch_events", annotations={"title": "Watch Events", "readOnlyHint": True})
    @logged_tool
    def watch_events(
        watch_id: Annotated[str, Field(description="Watch id from watch_list")],
        since: Annotated[int, Field(description="Return events with seq above this; default 0")] = 0,
        limit: Annotated[int, Field(description="Maximum events to return, 1 to 200; default 20")] = 20,
    ) -> dict:
        """Read one page of a watch's recorded events.

        WHEN to use: to see what changed on a watch; pass next_seq back as since for the next page.
        Sibling disambiguation: watch_list finds watches; this reads the events of one watch.
        Returns: watch_id, events (seq, ts in epoch seconds, kind, summary), next_seq and truncated.
        summary is the report line the wake showed, cut at 300 characters.
        """
        if since < 0:
            raise ValueError("since must be 0 or more")
        if since > MAX_SINCE:
            raise ValueError("since must be at most %d" % MAX_SINCE)
        if not 1 <= limit <= 200:
            raise ValueError("limit must be 1 to 200")
        try:
            page = store.events(watch_id, since, limit)
        except KeyError:
            raise ValueError("no such watch: %s" % watch_id) from None
        return {"watch_id": watch_id, **page}

    @mcp.tool(name="watch_now", annotations={"title": "Read Watch Now", "readOnlyHint": True})
    @logged_tool
    @off_loop
    def watch_now(
        watch_id: Annotated[str, Field(description="Watch id from watch_list")],
    ) -> dict:
        """Show what one watch sees right now, without waiting for a change.

        WHEN to use: to prove a watch reads the right thing, or to learn the state now before you wait
        for the next one. Not for polling: the same answer comes back for 60 seconds, and the wake comes
        by itself.
        Sibling disambiguation: watch_events reads what the watch told you before; watch_list shows its
        settings; this reads its source once.
        Returns: watch_id, source, active, and now: read_at (epoch seconds) with value and notes, or
        error, or pending when the source is slow. An azure or mcp watch gives its last good run, and
        read_at is that run's time, up to one interval ago. A chat's value is the lines of the last 24 hours that
        would have woken you. A timer's is its schedule. Long key-like text is masked. The watch's own
        place is not moved, so a change you see here still wakes you.
        """
        try:
            watch = store.get(watch_id)
        except KeyError:
            raise ValueError("no such watch: %s" % watch_id) from None
        if watch["source"] == "timer":
            now = {"read_at": int(time.time()), "value": timer.public(watch["cursor"]), "notes": []}
        else:
            now = reading.look(watch["source"], watch["target"])
        return {"watch_id": watch_id, "source": watch["source"],
                "active": not watch["closed"] and watch["stopped"] is None, "now": now}

    def watch_add(
        source: Annotated[str, Field(description="A source name from watch_sources")],
        target: Annotated[dict, Field(description="Target object with the source's required keys; see watch_sources. A process target is {node, checks, stale_after optional}; see the watching skill. An azure target is {check: a name, az: 1 to 5 argument lists of read-only az commands, predicate: {kind: appears, disappears, changes, above, below or expr}, interval optional}; see the predicate-watches skill. A github target is {repo: owner/name} with pr, or kind issue and issue, or kind release, or kind repo for the whole repository with optional events, skip_actors and interval; see the record-watches skill. A kb target is {topic: a knowledge topic key, which need not exist yet}. A mail target is {query: a mailbox search, subject: optional text the subject must hold, mailbox: optional address, where the mail server serves more than one}. An mcp target is {server: a mount the instance allows, tool: one the server marks readOnlyHint, predicate, and optional arguments, select such as rows[*].status_set[*], starts_with and interval}; see the predicate-watches skill. A chat target is {id, and optional keys such as text_chars: how much of a message a wake shows, 140 by default, and skip_openings: a list of plain strings; a post whose first characters are one of them, case included, wakes nobody, so name your own tag there, such as [my-tag]}; see the watching skill. A timer target is {every: a repeat such as 20m, 2h or 1d, or after: one delay, or at: one clock time with its offset such as 2026-01-31T09:00-05:00; every may be joined with after or at for its first tick; optional reset_by: ids of your other watches whose wake pushes this timer out, and hold_unanswered: true to hold ticks until you answer the last one with watch_tick}; see the watching skill")],
        owner: Annotated[str, Field(description="Owner as " + owner_help())],
        watch_id: Annotated[str | None, Field(description="1 to 64 letters, digits, _ . : - ; no spaces. Omit to have one made; the answer to the confirmed call names it.")] = None,
        days: Annotated[float | None, Field(description="Days before the watch expires, for any source including chat. Omit for no expiry; a timer without days ends after 30.")] = None,
        instructions: Annotated[str | None, Field(description="Optional. What the woken agent should do with what comes in, at most 4000 characters. Every wake from this watch shows it, apart from the incoming text. Say what to act on, what to ignore, the steps, where the result goes and what needs approval first. Name a skill or knowledge topic for a long procedure. Never a credential: watch_list and every wake show the text. Example: 'A message with no pull request link needs nothing: close the wake. Otherwise follow the review procedure in topic X, report to the operator in this session, and do not post.'")] = None,
        once: Annotated[bool, Field(description="True ends the watch after its first wake, for 'tell me when X is done'. Not for a timer: use after or at.")] = False,
        confirmed: Annotated[bool, Field(description="False returns a preview; True adds the watch")] = False,
    ) -> dict:
        """Add a watch that the service polls for an owner.

        WHEN to use: when an owner asks to be woken on changes to a source target; call
        watch_sources first for the target keys. Use source timer in place of /loop, a cron job or a
        scheduled wakeup, with the loop's prompt as instructions. A process target holds node (one of the
        served hosts), checks (1 to 128 objects, each with a unique name and a kind of
        tmux_session, process, heartbeat_file, log_match, changed, probe, json_above or json_value) and optional stale_after in seconds,
        default 300; a check name that the node already holds with another definition is refused.
        WRITE GUARD: with confirmed=True the service starts polling the source and wakes the
        owner by S2 whisper on each change. Without confirmed=True it returns a preview and
        changes nothing.
        INSTRUCTIONS: give instructions when the owner needs to be told how to handle a wake. They
        guide the woken agent and approve nothing: a post, merge, push, deploy or contact still needs
        its own approval.
        Sibling disambiguation: watch_edit changes a watch, watch_remove stops one; this adds one.
        Returns: a preview envelope when unconfirmed, or the added watch without its cursor. Both hold
        now, what the source shows at this moment, or why it could not be read: check it is what you
        mean to watch. A bad argument, a taken id or a source this instance cannot serve is an error.
        """
        instructions = clean_instructions(instructions)
        if watch_id is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", watch_id):
            raise ValueError("watch id must be 1 to 64 characters of letters, digits, _ . : -")
        if source not in SOURCES:
            raise ValueError("unknown source: %s" % source)
        if not config.owner_host_ok(owner):
            raise ValueError(config.owner_refusal(owner))
        if not isinstance(target, dict):
            raise ValueError("target must be a JSON object")
        required, optional = SOURCE_FIELDS[source]
        missing = sorted(set(required) - set(target))
        if missing:
            raise ValueError("target missing: %s" % ", ".join(missing))
        unknown = sorted(set(target) - set(required) - set(optional))
        if unknown:
            raise ValueError("target has unknown key(s): %s" % ", ".join(unknown))
        if source == "process":
            _check_process_target(target, store)
        if source == "chat":
            from watchwire_mcp import watch
            watch.check_target(target)
        if source == "servicenow":
            servicenow.check_target(target)
        if source == "github":
            from watchwire_mcp.adapters import github
            github.check_target(target)
        if source == "http_probe":
            from watchwire_mcp.adapters import http_probe
            http_probe.validate(target)
        if source == "azure":
            from watchwire_mcp.adapters import azure
            azure.validate(target)
        if source == "kb":
            from watchwire_mcp.adapters import kb
            kb.check_target(target)
        if source == "mail":
            from watchwire_mcp.adapters import mail
            mail.check_target(target)
        if source == "mcp":
            from watchwire_mcp.adapters import mcp as mcp_source
            mcp_source.validate(target)
        if source == "timer":
            timer.check_target(target, int(time.time()), config.timer_floor())
            _check_reset_by(target, owner, store)
            if once:
                raise ValueError(ONCE_TIMER)
        if days is not None:
            expiry(days, 0)
        if watch_id is not None:
            try:
                store.get(watch_id)
            except KeyError as exc:
                log.debug("%s skipped %s", "watch_add", type(exc).__name__)
                pass
            else:
                raise ValueError("watch already exists: %s" % watch_id)
        reason = availability.unavailable(source, live=True)
        if reason is not None:
            raise ValueError("source %s is not available on this instance: %s. %s"
                             % (source, reason, availability.invitation(source, reason)))
        if source == "mcp":
            _check_mcp_read_only(target)
        extra, cursor, expires = {}, None, None
        if source == "timer":
            now = int(time.time())
            cursor = timer.start(target, now)
            if days is None:
                expires = timer.default_expiry(target, cursor, now)
            elif cursor["next"] >= now + days * 86400:
                raise ValueError("timer would end before its first tick: give more days")
            extra = {"timer": {"first_at": cursor["next"], "notes": timer.notes(target)}}
        else:
            extra = {"now": reading.look(source, target)}
        if not confirmed:
            return {
                "confirmation_required": True,
                "action": "add watch",
                "consequence": "The service will poll this source for this owner and wake them "
                               "by S2 whisper on each change.",
                "target": {"watch_id": watch_id, "source": source, "owner": owner,
                           "target": target, "days": days, "instructions": instructions, "once": once},
                **extra,
            }
        if watch_id is None:
            watch_id = "%s-%s" % (source, secrets.token_hex(4))
        # The process check is re-run under the lock, so two overlapping adds cannot both pass it.
        with PROCESS_ADD_LOCK if source == "process" else nullcontext():
            if source == "process":
                _check_process_target(target, store)
            watch = store.add(watch_id, source, target, owner, days=days, instructions=instructions,
                              cursor=cursor, expires=expires, once=once)
        log.info("watch added id=%s source=%s instructions_chars=%d", watch_id, source,
                 len(instructions or ""))
        return {"added": public_watch(watch), **extra}

    # Python 3.13 strips docstring indentation, so the gap inside the phrase is any whitespace.
    watch_add.__doc__ = re.sub(r"one of the\s+served hosts", lambda _m: config.hosts_text(),
                               watch_add.__doc__, count=1)
    mcp.tool(name="watch_add", annotations={"title": "Add Watch", "readOnlyHint": False})(logged_tool(off_loop(watch_add)))

    @mcp.tool(name="watch_edit", annotations={"title": "Edit Watch", "readOnlyHint": False})
    @logged_tool
    def watch_edit(
        watch_id: Annotated[str, Field(description="Watch id from watch_list")],
        owner: Annotated[str, Field(description="Owner as " + owner_help() + "; must match the watch's owner")],
        instructions: Annotated[str | None, Field(description="New instructions, at most 4000 characters, in place of the old ones. An empty string removes them. Omit to keep them. Never a credential.")] = None,
        days: Annotated[float | None, Field(description="New end time, in days from now. 0 means it never ends, which a timer refuses. Omit to keep the end time.")] = None,
        once: Annotated[bool | None, Field(description="True ends the watch after its next wake; False keeps it going. Omit to keep it as it is. Not for a timer.")] = None,
        confirmed: Annotated[bool, Field(description="False returns a preview; True saves the change")] = False,
    ) -> dict:
        """Change a live watch in place: its instructions, its end time or whether it ends after one wake.

        WHEN to use: when a watch should tell you something else or run longer or shorter. The watch keeps
        its place, so nothing is missed and nothing is told twice. To watch another target, add another
        watch.
        WRITE GUARD: with confirmed=True the change is saved and the next wake shows it. Without
        confirmed=True it returns a preview and changes nothing.
        Sibling disambiguation: watch_tick moves a timer's next wake; watch_remove ends a watch; this
        changes one that is live. A closed or stopped watch is refused.
        Returns: a preview envelope with before and after when unconfirmed, or the edited watch.
        """
        try:
            watch = store.get(watch_id)
        except KeyError:
            raise ValueError("no such watch: %s" % watch_id) from None
        if watch["owner"] != owner:
            raise ValueError("owner does not match: %s" % watch_id)
        over = "this watch has ended: %s. Remove it and add a new one" % watch_id
        if watch["closed"] or watch["stopped"]:
            raise ValueError(over)
        is_timer, changes = watch["source"] == "timer", {}
        if instructions is not None:
            changes["instructions"] = clean_instructions(instructions) if instructions != "" else None
        if days is not None:
            if days == 0 and is_timer:
                raise ValueError("a timer always ends: give days above 0")
            changes["expires"] = None if days == 0 else expiry(days, int(time.time()))
            if is_timer and watch["cursor"]["next"] >= changes["expires"]:
                raise ValueError("timer would end before its next tick: give more days")
        if once is not None:
            if is_timer:
                raise ValueError(ONCE_TIMER)
            changes["once"] = once
        if not changes:
            raise ValueError("nothing to change: give instructions, days or once")
        if not confirmed:
            return {
                "confirmation_required": True,
                "action": "edit watch",
                "consequence": "The watch goes on from the same place with these values.",
                "target": {"watch_id": watch_id, "owner": owner,
                           "before": {name: watch[name] for name in changes}, "after": changes},
            }
        try:
            edited = store.edit(watch_id, owner, changes)
        except KeyError:
            raise ValueError(over) from None
        log.info("watch edited id=%s fields=%s", watch_id, ",".join(sorted(changes)))
        return {"edited": public_watch(edited)}

    @mcp.tool(name="watch_tick", annotations={"title": "Answer Timer Tick", "readOnlyHint": False})
    @logged_tool
    def watch_tick(
        watch_id: Annotated[str, Field(description="Id of one of your timer watches")],
        owner: Annotated[str, Field(description="Owner as " + owner_help() + "; must match the watch's owner")],
        next_in: Annotated[str | None, Field(description="When to wake you next, counted from now, such as 45m or 6h; at least a minute. On a repeating timer, at least the shortest repeat watch_sources gives. Omit to keep the time already set.")] = None,
        reason: Annotated[str | None, Field(description="One line on why you chose that time, at most 200 characters. watch_list and the next wake show it. Never a credential.")] = None,
        quiet: Annotated[bool, Field(description="True when this tick changed nothing. Quiet ticks in a row are counted; False ends the run.")] = False,
        confirmed: Annotated[bool, Field(description="False returns a preview; True saves the answer")] = False,
    ) -> dict:
        """Answer a timer tick: set when the next one comes, say why, or mark it quiet.

        WHEN to use: at the end of the work a timer woke you for, or at any time to move a live timer.
        A repeating timer goes on without it, so a forgotten answer never ends a loop: next_in moves
        one tick, and the repeat interval counts on from there.
        WRITE GUARD: with confirmed=True the timer's schedule changes. Without confirmed=True it
        returns a preview and changes nothing. A routine tick may go straight to confirmed=True.
        Sibling disambiguation: watch_add makes a timer and watch_remove ends it; this moves a live one.
        Returns: a preview envelope when unconfirmed, or timer: next_at (epoch seconds), ticks,
        quiet_run, waiting_for_answer, held and reason. notes says when a time was raised to a minute.
        """
        try:
            watch = store.get(watch_id)
        except KeyError:
            raise ValueError("no such watch: %s" % watch_id) from None
        if watch["owner"] != owner:
            raise ValueError("owner does not match: %s" % watch_id)
        if watch["source"] != "timer":
            raise ValueError("not a timer: %s" % watch_id)
        over = "this timer has ended: %s. Remove it and add a new one" % watch_id
        if watch["closed"] or watch["stopped"]:
            raise ValueError(over)
        now = int(time.time())

        def change(state):
            if next_in is not None and watch["target"].get("every") is not None:
                timer.check_floor(next_in, "next_in", config.timer_floor())
            after = timer.answered(state, now, next_in, reason, quiet)
            if next_in is not None and watch["expires"] is not None and after["next"] >= watch["expires"]:
                raise ValueError("next_in is past the timer's own end; add a new timer with more days")
            return after

        after = change(watch["cursor"])
        note = timer.rounded(next_in, "next_in") if next_in is not None else None
        notes = [note] if note else []
        if not confirmed:
            return {
                "confirmation_required": True,
                "action": "answer timer tick",
                "consequence": "The timer's next wake and its notes change as shown.",
                "target": {"watch_id": watch_id, "owner": owner, "timer": timer.public(after)},
                "notes": notes,
            }
        try:
            after = store.change_cursor(watch_id, change)
        except KeyError:
            raise ValueError(over) from None
        return {"timer": timer.public(after), "notes": notes}

    @mcp.tool(name="watch_remove", annotations={"title": "Remove Watch", "readOnlyHint": False})
    @logged_tool
    def watch_remove(
        watch_id: Annotated[str, Field(description="Watch id from watch_list")],
        owner: Annotated[str, Field(description="Owner as " + owner_help() + "; must match the watch's owner")],
        confirmed: Annotated[bool, Field(description="False returns a preview; True removes the watch")] = False,
    ) -> dict:
        """Remove one of an owner's watches and its stored events.

        WHEN to use: when an owner asks to stop a watch.
        WRITE GUARD: with confirmed=True the service stops polling the watch and deletes its
        stored events. Without confirmed=True it returns a preview and changes nothing.
        Sibling disambiguation: watch_add creates a watch; this removes one.
        Returns: a preview envelope when unconfirmed, or the removed watch id.
        """
        try:
            watch = store.get(watch_id)
        except KeyError:
            raise ValueError("no such watch: %s" % watch_id) from None
        if watch["owner"] != owner:
            raise ValueError("owner does not match: %s" % watch_id)
        if not confirmed:
            return {
                "confirmation_required": True,
                "action": "remove watch",
                "consequence": "The service stops polling this watch and its stored events are "
                               "deleted.",
                "target": {"watch_id": watch_id, "owner": owner, "source": watch["source"]},
            }
        try:
            store.remove(watch_id, owner)
        except KeyError:
            raise ValueError("no such watch: %s" % watch_id) from None
        log.info("watch removed id=%s source=%s owner=%s", watch_id, watch["source"], owner)
        return {"removed": watch_id}

    @mcp.tool(name="watch_report", annotations={"title": "Report Processes", "readOnlyHint": False})
    @logged_tool
    def watch_report(
        node: Annotated[str, Field(description="Node name: " + config.hosts_text())],
        report: Annotated[dict, Field(description="Object of process name to true (up) or false (down); at most 128 entries")],
        unread: Annotated[list[str] | None, Field(description="Names in report that are false only because the pusher could not read or run them. Their wake says so in place of down.")] = None,
        confirmed: Annotated[bool, Field(description="False returns a preview; True stores the report")] = False,
    ) -> dict:
        """Store a node's process report, replacing its previous one.

        WHEN to use: when a node pushes its current process states so process watches can read them.
        Caller: the pusher on that node, every cycle. Agents do not call this tool; they use watch_add.
        WRITE GUARD: with confirmed=True the stored report for this node is replaced and process
        watches read it. Without confirmed=True it returns a preview and changes nothing.
        Sibling disambiguation: watch_add creates a watch that reads this report; this stores the report.
        Returns: a preview envelope when unconfirmed. When confirmed, stored (the node, the process
        count and the received time) and checks (the node's active process check list). The pusher
        runs that list on its next cycle, so the answer's checks is what it reports next time.
        """
        if node not in config.HOSTS:
            raise ValueError(node_error())
        if not isinstance(report, dict):
            raise ValueError("report must be a JSON object of process name to bool")
        if len(report) > MAX_CHECKS:
            raise ValueError("report must have at most %d processes" % MAX_CHECKS)
        for name, up in report.items():
            if not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", name):
                raise ValueError("process name is invalid: %s" % name)
            if type(up) is not bool:
                raise ValueError("process value must be a bool: %s" % name)
        for name in unread or ():
            if report.get(name) is not False:
                raise ValueError("unread name must be false in report: %s" % name)
        if not confirmed:
            return {
                "confirmation_required": True,
                "action": "store process report",
                "consequence": "Replaces this node's stored report; process watches read it.",
                "target": {"node": node, "processes": len(report)},
            }
        received = store.put_report(node, {**report, **dict.fromkeys(unread or (), process.UNREAD)})
        return {"stored": {"node": node, "processes": len(report), "received": received},
                "checks": store.node_checks(node)}

    tools = sdk.registered_tools(mcp)
    expected = len(tools)
    if expected == 0:
        raise RuntimeError("build_server registered no tools; nothing would be wrapped in refusing()")
    wrapped = 0
    for registered in tools.values():
        registered.fn = sdk.refusing(registered.fn)
        wrapped += 1
    if wrapped != expected:
        raise RuntimeError("build_server wrapped %d of %d registered tools" % (wrapped, expected))
    return mcp


DECLARATION_PATH = "/whisper/declaration"
DELIVER_PATH = "/whisper/deliver"
DECLARATION = {"whisper": 1, "session": config.RELAY_SESSION, "deliver": DELIVER_PATH,
               "accepts": ["message"]}
_DELIVER_MAX_BYTES = 65536


def add_whisper_routes(mcp, relay_hash):
    """Register the host agent's two routes. Each checks the Host header, then the relay bearer."""
    from starlette.responses import JSONResponse

    def refuse(request, status, reason):
        log.warning("whisper route refused status=%s reason=%s", status, reason)
        return JSONResponse({"error": reason}, status_code=status)

    def check(request):
        if request.headers.get("host") not in config.allowed_hosts():
            return refuse(request, 421, "host")
        values = request.headers.getlist("authorization")
        presented = ""
        if len(values) == 1 and values[0].startswith("Bearer "):
            presented = values[0][len("Bearer "):]
        digest = hashlib.sha256(presented.encode("utf-8")).hexdigest()
        if len(values) != 1 or not hmac.compare_digest(digest, relay_hash):
            return refuse(request, 401, "bearer")
        return None

    async def declaration(request):
        refused = check(request)
        if refused is not None:
            return refused
        return JSONResponse(DECLARATION)

    async def deliver(request):
        refused = check(request)
        if refused is not None:
            return refused
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit()
                                     or int(declared) > _DELIVER_MAX_BYTES):
            return refuse(request, 413, "too large")
        chunks, total = [], 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > _DELIVER_MAX_BYTES:
                return refuse(request, 413, "too large")
            chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            document = json.loads(raw)
        except ValueError as exc:
            log.debug("%s skipped %s", "deliver", type(exc).__name__)
            document = None
        if not (isinstance(document, dict)
                and all(isinstance(document.get(key), str) for key in ("id", "type", "body"))):
            return refuse(request, 400, "malformed")
        # node-whisper mints each whisper id as secrets.token_hex(6): 12 lowercase hex characters. Any other body id
        # could hold a newline or a space that forges a line, so it is logged as <invalid>, never as sent.
        shown = document["id"] if WHISPER_ID.fullmatch(document["id"]) else "<invalid>"
        log.info("whisper reply id=%s", shown)
        return JSONResponse({"status": "accepted", "id": document["id"]})

    mcp.custom_route(DECLARATION_PATH, methods=["GET"])(declaration)
    mcp.custom_route(DELIVER_PATH, methods=["POST"])(deliver)


WHISPER_ID = re.compile(r"[0-9a-f]{12}")


def build_http_app(mcp, gate, relay_hash=None):
    if config.agent_url() and relay_hash is None:
        raise ValueError("relay hash required when WATCHWIRE_AGENT_URL is set")
    gate.install(mcp)
    log_tool_calls(mcp)
    if config.agent_url():
        add_whisper_routes(mcp, relay_hash)
    return EarlyAnswer(gate.middleware(sdk.http_app(mcp, transport_security()), sdk.MCP_PATH))


def main():
    import threading

    import uvicorn

    config.setup_logging()
    config.load_secret_files()
    config.take_secrets()
    missing = config.missing_settings()
    if missing:
        log.error("settings unset, refusing to start: %s", ", ".join(missing))
        raise SystemExit(1)
    try:
        value = admin_token()
    except RuntimeError:
        log.error("admin token unavailable, refusing to start")
        raise SystemExit(1) from None
    if len(value) < 32:
        log.error("admin token too short, refusing to start")
        raise SystemExit(1)
    try:
        agent = config.agent_url()
    except ValueError:
        log.error("agent url invalid, refusing to start")
        raise SystemExit(1) from None
    try:
        config.mcp_urls()
    except ValueError:
        log.error("mcp urls invalid, refusing to start")
        raise SystemExit(1) from None
    try:
        config.mcp_bearers()
    except ValueError:
        log.error("mcp bearers invalid, refusing to start")
        raise SystemExit(1) from None
    try:
        floor = config.timer_floor()
    except ValueError:
        log.error("timer floor invalid, refusing to start")
        raise SystemExit(1) from None
    relay_hash = None
    if agent:
        bearer = config.relay_bearer()
        if bearer is None and config.relay_bearer_entry():
            bearer = (vault_value(config.relay_bearer_entry()) or "").strip() or None
            config.keep_relay_bearer(bearer)
        if bearer is None:
            log.error("relay bearer unavailable, refusing to start")
            raise SystemExit(1)
        if len(bearer) < 32:
            log.error("relay bearer too short, refusing to start")
            raise SystemExit(1)
        if hmac.compare_digest(bearer.encode("utf-8"), value.encode("utf-8")):
            log.error("relay bearer equals the admin token, refusing to start")
            raise SystemExit(1)
        relay_hash = hashlib.sha256(bearer.encode("utf-8")).hexdigest()
    store = Store(config.db_path())
    from watchwire_mcp import health, poller, wake

    poller.patch_github()
    poller.patch_process(store)
    poller.raise_timers(store, floor)
    poller.start_runtime(admin_token)
    mcp = build_server(store)
    gate = AdminTokenGate(hashlib.sha256(value.encode("utf-8")).hexdigest())
    app = build_http_app(mcp, gate, relay_hash)
    stop = threading.Event()
    loop = poller.Poller(store, wake.send, beat=health.beat)
    thread = threading.Thread(target=loop.run, args=(stop,), daemon=True)
    thread.start()
    threading.Thread(target=health.end_if_stuck, args=(lambda: loop.moved, stop), daemon=True).start()
    log.info("start version=%s sdk=%s", config.VERSION, importlib.metadata.version("mcp"))
    log.info("listening port=%s", config.port())
    # uvicorn sends itself the same signal again once it has stopped. The default SIGTERM would end the process
    # there, before the finally below. This handler raises KeyboardInterrupt instead, which uvicorn.run takes.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        uvicorn.run(app, host=config.bind(), port=config.port(), timeout_graceful_shutdown=STOP_REQUESTS_SECONDS,
                    **UVICORN_LOGGING)
    finally:
        stop.set()
        thread.join(timeout=STOP_POLLER_SECONDS)


if __name__ == "__main__":
    main()
