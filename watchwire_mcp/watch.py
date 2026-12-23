"""Chat and watch helpers for watchwire-mcp: the call a watch adapter reads through, the transient-fault
rule, the effective chat options and one poll round over the chat watches."""
import json
import re
import socket
import ssl
import time
import urllib.error

from watchwire_mcp.checks import bounded_search, regex_too_complex
from watchwire_mcp.config import agent_tag_openings, env
from watchwire_mcp.digest import CUT
from watchwire_mcp.mcpcall import client_for, forget


KEYS = ("match", "text_chars", "max_messages", "include_system", "flags", "agent_posts",
        "skip_openings")

DEFAULTS = {"match": None, "text_chars": 140, "max_messages": 20, "include_system": False, "flags": [],
            "agent_posts": False, "skip_openings": []}

# An agent's post opens with a robot emoji or a hyphenated lower-case session tag such as
# [helper-bot]. A human tag such as [urgent] or [p1] is not one, so an agent tag with no hyphen is
# named in WATCHWIRE_AGENT_TAGS. A watch skips agent posts unless its agent_posts option is true.
AGENT = re.compile(r"^(?:🤖|\[[a-z0-9]+(?:-[a-z0-9]+)+\])")

# The same text in the same watch within this window wakes it once. Text shorter than
# REPEAT_MIN_CHARS, such as "ok" or "yes", always wakes.
REPEAT_MS = 30 * 60 * 1000
REPEAT_MIN_CHARS = 6

# Membership events in a chat read with include_system. They wake the watch whatever "match" says.
MEMBER = re.compile(r"ThreadActivity/(AddMember|DeleteMember|MemberJoined|MemberLeft)", re.I)


# watch_add's bounds on a chat target. A target outside them is refused at add, so the poller never
# meets a value it cannot parse.
TEXT_CHARS_MAX = 4000
MAX_MESSAGES_MAX = 200
POLL_SECONDS_MIN = 15
POLL_SECONDS_MAX = 86400
FLAGS_MAX = 20
FLAG_KEYS = ("label", "sender", "text", "not_self")
OPERATOR_IDS_MAX = 50
SKIP_OPENINGS_MAX = 20
SKIP_OPENING_CHARS_MAX = 64


def _int_in(value, low, high):
    return type(value) is int and low <= value <= high


def _owner_regex(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError("chat %s must be a non-empty string" % label)
    try:
        re.compile(value, re.I)
    except re.error:
        raise ValueError("chat %s does not compile" % label) from None
    if regex_too_complex(value):
        raise ValueError("chat %s is too complex" % label)


def check_target(target):
    """Refuse a chat target the poller could not parse or would run unbounded. Raises ValueError."""
    if not isinstance(target.get("id"), str) or not target["id"]:
        raise ValueError("chat id must be a non-empty string")
    if "match" in target:
        _owner_regex(target["match"], "match")
    if "text_chars" in target and not _int_in(target["text_chars"], 1, TEXT_CHARS_MAX):
        raise ValueError("chat text_chars must be an integer 1 to %d" % TEXT_CHARS_MAX)
    if "max_messages" in target and not _int_in(target["max_messages"], 1, MAX_MESSAGES_MAX):
        raise ValueError("chat max_messages must be an integer 1 to %d" % MAX_MESSAGES_MAX)
    if "poll_seconds" in target and not _int_in(target["poll_seconds"], POLL_SECONDS_MIN,
                                                POLL_SECONDS_MAX):
        raise ValueError("chat poll_seconds must be an integer %d to %d"
                         % (POLL_SECONDS_MIN, POLL_SECONDS_MAX))
    for key in ("include_system", "agent_posts"):
        if key in target and type(target[key]) is not bool:
            raise ValueError("chat %s must be true or false" % key)
    if "operator_ids" in target:
        ids = target["operator_ids"]
        if (not isinstance(ids, list) or len(ids) > OPERATOR_IDS_MAX
                or not all(isinstance(i, str) and i for i in ids)):
            raise ValueError("chat operator_ids must be a list of up to %d non-empty strings"
                             % OPERATOR_IDS_MAX)
    if "skip_openings" in target:
        openings = target["skip_openings"]
        # A blank opening starts every post, so it would silence the watch.
        if (not isinstance(openings, list) or len(openings) > SKIP_OPENINGS_MAX
                or not all(isinstance(o, str) and o.strip() and len(o) <= SKIP_OPENING_CHARS_MAX
                           for o in openings)):
            raise ValueError("chat skip_openings must be a list of up to %d non-blank strings of at most "
                             "%d characters" % (SKIP_OPENINGS_MAX, SKIP_OPENING_CHARS_MAX))
    if "flags" in target:
        flags = target["flags"]
        if not isinstance(flags, list) or len(flags) > FLAGS_MAX:
            raise ValueError("chat flags must be a list of up to %d rules" % FLAGS_MAX)
        for rule in flags:
            if not isinstance(rule, dict) or set(rule) - set(FLAG_KEYS):
                raise ValueError("chat flag rule must be an object with keys from: %s"
                                 % ", ".join(FLAG_KEYS))
            if not isinstance(rule.get("label"), str) or not re.fullmatch(r"\S{1,64}", rule["label"]):
                raise ValueError("chat flag label must be 1 to 64 characters with no space")
            for key in ("sender", "text"):
                if key in rule:
                    _owner_regex(rule[key], "flag " + key)
            if "not_self" in rule and type(rule["not_self"]) is not bool:
                raise ValueError("chat flag not_self must be true or false")


def _search(regex, text):
    """re.search for an owner's compiled regex, run bounded in a child process (checks.bounded_search),
    so a pattern that backtracks on a crafted message never stalls the poller."""
    pattern = ("(?i)" if regex.flags & re.I else "") + regex.pattern
    return bounded_search(pattern, text)[0]


def watch_call(adapter):
    """The call an adapter reads through: its own default_call when MOUNT is None, else its MCP mount.
    A mount call that raises drops that mount's cached client, so the next call builds a fresh one."""
    if adapter.MOUNT is None:
        return adapter.default_call
    mount = adapter.MOUNT

    def call(tool, args):
        try:
            return client_for(mount).call(tool, args)
        except Exception:
            forget(mount)
            raise
    return call


TRANSIENT_WATCH_TEXT = ("quota", "timed out", "timeout", "temporarily", "connection reset",
                        "connection refused", "nodename nor servname", "name or service not known",
                        "bad gateway", "service unavailable", "gateway time-out",
                        "api rate limit exceeded for")  # GitHub's hourly limit, an HTTP 403 that ends by itself

TRANSIENT_WATCH_HTTP = re.compile(r"\b(http|status|code)\D{0,12}\b(502|503|504)\b")


def watch_transient(e):
    """True for a fault a watch skips this round without counting: an HTTP 5xx, a network or TLS fault,
    a bad JSON reply, or an error text naming one of TRANSIENT_WATCH_TEXT or a 502, 503 or 504 status.
    Any other ValueError, such as an adapter's record-not-found, is a hard failure."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500
    if isinstance(e, (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
                      ssl.SSLError, json.JSONDecodeError)):
        return True
    if isinstance(e, ValueError):
        return False
    text = str(e).lower()
    return any(s in text for s in TRANSIENT_WATCH_TEXT) or bool(TRANSIENT_WATCH_HTTP.search(text))


_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def user_key(value):
    """A Teams user id reduced to its lower-case GUID, so the raw contact URL
    (".../contacts/8:orgid:<guid>"), the "8:orgid:<guid>" form and a bare GUID all compare equal.
    A value with no GUID is kept as-is, stripped and lower-cased; an empty value gives ""."""
    value = (value or "").strip()
    found = _GUID.findall(value)
    return found[-1].lower() if found else value.lower()


OWN_CAP = 20


def _repeat(recent, name, text, ms):
    """True when text gave a NEW line in this chat less than REPEAT_MS from ms, in either direction,
    so a read in any order gives the same answer. The window runs from the last text that woke.
    Otherwise records it, drops entries past the window, and returns False. Text under REPEAT_MIN_CHARS is never a repeat."""
    if recent is None or len(text) < REPEAT_MIN_CHARS:
        return False
    held = recent.setdefault(name, {})
    prev = held.get(text)
    if prev is not None and abs(ms - prev) < REPEAT_MS:
        return True
    newest = max([ms] + list(held.values()))
    for old in [k for k, v in held.items() if newest - v >= REPEAT_MS]:
        del held[old]
    held[text] = ms
    return False


def _shown(text, limit):
    """The chat text a line carries: whole, or cut at limit with a mark that says how much is missing."""
    return text if len(text) <= limit else text[:limit] + CUT % (len(text) - limit)


def poll_once(client, chats, seen=None, self_name=None, self_ids=None, own=None, gap=2.0, recent=None):
    """Read each chat from its cursor; return the NEW lines for messages newer than it.

    chats: options(state), one entry per chat with id, last_seen_ms, match (a compiled regex, or None:
    when given, only messages whose text matches give a NEW line), text_chars and max_messages.
    seen: a dict of in-memory cursors, raised to the largest id read in each chat, matched or
    not, so an unmatched message is never read twice by this process. A read that returns
    max_messages messages, or that the tool marks incomplete, adds a CAPPED line: the tool returns
    the newest messages first, so older ones may have been passed over.
    self_name: the watching agent's own guest name. A message whose sender is exactly that name is
    passed over like an unmatched one: it raises seen but never wakes the watch, so a post of
    its own does not wake it.
    self_ids: user_key values of the watching agent's own chat users. A message whose sender_user_id
    reduces to one of them is passed over the same way, whatever its sender display text: a post
    made through a bot as the operator carries the raw contact URL as its sender, a typed one his
    name, and both carry the same sender_user_id.
    own: when a dict, each skipped own post is held in own[chat] as an OWN line, the last OWN_CAP
    kept, and the held lines are returned, oldest first, ahead of the NEW lines on a poll that has
    a NEW or MEMBER line, then cleared. Held lines live only in this process.
    gap: seconds slept after each chat is read; 0 skips the sleep.
    An agent post (AGENT) is passed over unless the chat's agent_posts is true. A post that opens with
    one of the chat's skip_openings is passed over always, so an owner that hears other agents need not
    hear its own posts.
    recent: when a dict, text -> id of its last NEW line per chat, so the same text within
    REPEAT_MS wakes the watch once. Held only in this process.
    """
    lines, flags = [], []
    for name, c in chats.items():
        cursor = int(c["last_seen_ms"])
        if seen is not None:
            cursor = max(cursor, seen.get(name, 0))
        max_messages = c["max_messages"]
        match = c["match"]
        text_chars = c["text_chars"]
        out = client.call("teams_get_chat_messages", {
            "chatId": c["id"], "sinceEpochMs": cursor + 1,
            "maxPages": 3 if max_messages > 20 else 1, "maxMessages": max_messages,
            "maxBytes": 200000 if max_messages > 20 else 20000,
            "includeSystem": c["include_system"]})
        msgs = out.get("messages", [])
        for m in msgs:
            if int(m["id"]) > cursor:
                if seen is not None:
                    seen[name] = max(seen.get(name, 0), int(m["id"]))
                text = " ".join((m.get("text") or "").split())
                mine = bool(self_name and (m.get("sender") or "").strip() == self_name) or bool(
                    self_ids and user_key(m.get("sender_user_id")) in self_ids)
                if mine:
                    if own is not None:
                        held = own.setdefault(name, {"lines": [], "dropped": 0})
                        held["lines"].append("OWN %s id=%s ts=%s type=%s from=%s :: %s" % (
                            name, m["id"], m.get("ts", ""), m.get("type", ""),
                            m.get("sender", "")[-60:], _shown(text, text_chars)))
                        if len(held["lines"]) > OWN_CAP:
                            held["dropped"] += len(held["lines"]) - OWN_CAP
                            del held["lines"][:-OWN_CAP]
                    continue
                mtype = m.get("type") or ""
                if MEMBER.search(mtype):
                    lines.append("MEMBER %s id=%s ts=%s type=%s :: %s" % (
                        name, m["id"], m.get("ts", ""), mtype, _shown(text, text_chars)))
                    continue
                if mtype.lower().startswith("threadactivity/"):
                    continue
                if not c.get("agent_posts") and (AGENT.match(text) or text.startswith(agent_tag_openings())):
                    continue
                if text.startswith(c.get("skip_openings") or ()):
                    continue
                if match is not None and not _search(match, text):
                    continue
                if _repeat(recent, name, text, int(m["id"])):
                    continue
                for rule in c["flags"]:
                    if _fires(rule, m, text, self_name, (self_ids or set()) | c["operator_ids"]):
                        flags.append("FLAG %s %s id=%s" % (rule["label"], name, m["id"]))
                lines.append("NEW %s id=%s ts=%s type=%s from=%s :: %s" % (
                    name, m["id"], m.get("ts", ""), m.get("type", ""),
                    m.get("sender", "")[-60:], _shown(text, text_chars)))
        if len(msgs) >= max_messages or out.get("complete") is False or out.get("next_page_token"):
            lines.append("CAPPED %s: %d messages in one read, more remain; read this chat from its cursor" % (name, len(msgs)))
        if gap:
            time.sleep(gap)
    shown = []
    if own and any(l.startswith(("NEW ", "MEMBER ")) for l in lines):
        for name in sorted(own):
            held = own[name]
            if held["dropped"]:
                shown.append("OWN %s ... %d earlier own posts not shown" % (name, held["dropped"]))
            shown.extend(held["lines"])
        own.clear()
    return flags + shown + lines


def _fires(rule, m, text, self_name, not_ids):
    """True when every part the flag rule gives matches message m."""
    sender = (m.get("sender") or "").strip()
    if rule["sender"] is not None and not _search(rule["sender"], sender):
        return False
    if rule["text"] is not None and not _search(rule["text"], text):
        return False
    if rule["not_self"] and ((self_name and sender == self_name) or user_key(m.get("sender_user_id")) in not_ids):
        return False
    return True


def options(state):
    """Each chat's effective options, keyed by chat name, as poll_once takes them.

    Per chat: its own key, else the top-level key, else the default (no match, text_chars 140,
    max_messages 20). When WATCHWIRE_EXAMPLE names a file, its top-level keys win over the state
    file's top-level keys, and its per-chat keys win over the state file's keys for the same chat
    name, so a change to the tracked example reaches a running node without touching its cursors.
    The id and cursor always come from the state file; a chat only in the example is ignored.
    """
    example = env("EXAMPLE")
    top = {k: state[k] for k in KEYS if k in state}
    operator_ids = state.get("operator_ids", [])
    ex_chats = {}
    if example:
        with open(example) as f:
            ex = json.load(f)
        top.update({k: ex[k] for k in KEYS if k in ex})
        operator_ids = ex.get("operator_ids", operator_ids)
        ex_chats = ex.get("chats", {})
    out = {}
    for name, c in state["chats"].items():
        eff = dict(DEFAULTS, **top)
        eff.update({k: c[k] for k in KEYS if k in c})
        eff.update({k: ex_chats[name][k] for k in KEYS if name in ex_chats and k in ex_chats[name]})
        out[name] = {"id": c["id"], "last_seen_ms": c["last_seen_ms"],
                     "match": re.compile(eff["match"], re.I) if eff["match"] else None,
                     "text_chars": int(eff["text_chars"]), "max_messages": int(eff["max_messages"]),
                     "include_system": bool(eff["include_system"]),
                     "agent_posts": bool(eff["agent_posts"]),
                     "skip_openings": tuple(" ".join(o.split()) for o in eff["skip_openings"]),
                     "flags": [{"label": str(r["label"]),
                                "sender": re.compile(r["sender"], re.I) if r.get("sender") else None,
                                "text": re.compile(r["text"], re.I) if r.get("text") else None,
                                "not_self": bool(r.get("not_self"))} for r in eff["flags"]],
                     "operator_ids": {k for k in (user_key(v) for v in operator_ids) if k}}
    return out
