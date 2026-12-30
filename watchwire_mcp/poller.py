"""Poll loop for watchwire-mcp: poll live watches, wake each owner once, save cursors after a sent wake."""

import logging
import concurrent.futures
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse

from watchwire_mcp import config, wake
from watchwire_mcp.adapters import timer
from watchwire_mcp.digest import mask

log = logging.getLogger(__name__)

CHAT_POLL_SECONDS = 60
CHAT_FIELDS = ("match", "text_chars", "max_messages", "include_system", "flags", "agent_posts",
               "skip_openings")
# One slow read must not hold up the other watches. Chat reads and record reads each have their own small pool,
# and a round waits ROUND_SECONDS at most: a read still going is collected by a later round.
CHAT_READERS = 4
RECORD_READERS = 4
ROUND_SECONDS = 10
TIMER_RETRY_SECONDS = 60  # a due timer whose owner has no session is tried again this often
INLINE_SOURCES = ("azure", "mcp", "process")  # these answer from memory or the store, never from the network
WID_PATTERNS = (
    re.compile(r"^(?:NEW|CLOSED|EXPIRED|STOPPED|MEMBER) (\S+)(?: |$)"),
    re.compile(r"^CAPPED (\S+):"),
    re.compile(r"^FLAG \S+ (\S+) id="),
)


def wid_of(line):
    for pattern in WID_PATTERNS:
        match = pattern.match(line)
        if match:
            return match.group(1)
    return None


def paged_call(tool, args, run=subprocess.run):
    pages = [] if args.get("one_page") else ["--paginate"]
    proc = run(["gh", "api", *pages, tool], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("gh api %s: %s" % (tool, proc.stderr[:200]))
    decoder = json.JSONDecoder()
    text = proc.stdout
    found = []
    index = 0
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        page, index = decoder.raw_decode(text, index)
        found.append(page)
    from watchwire_mcp.adapters import github
    return github._merge(found)


def patch_github():
    from watchwire_mcp.adapters import github
    github.default_call = paged_call


def patch_process(store, clock=time.time):
    from watchwire_mcp.adapters import process
    process.default_call = lambda tool, args: store.get_report(args["node"], now=int(clock()))


def raise_timers(store, floor):
    """At start, bring each stored timer that repeats more often than floor up to it. A timer is never dropped:
    one that cannot be read is left for the first round, which stops it and tells its owner."""
    if floor is None:
        return
    for wid, held in sorted(store.poll_set().items()):
        if held["source"] != "timer":
            continue
        try:
            if store.change_target(wid, lambda target, state: timer.raised(target, state, floor)):
                log.info("timer raised to the shortest repeat: wid=%s every=%s", wid, floor)
        except Exception as exc:
            log.warning("timer not raised: wid=%s error=%s", wid, type(exc).__name__)


def start_runtime(token):
    direct = [config.public_host()] if config.public_host() else []
    direct += [urllib.parse.urlsplit(url).hostname for url in config.mcp_urls().values()]
    if direct:
        for key in ("NO_PROXY", "no_proxy"):
            hosts = [part.strip() for part in os.environ.get(key, "").split(",")]
            hosts = [host for host in hosts if host]
            hosts.extend(host for host in dict.fromkeys(direct) if host not in hosts)
            os.environ[key] = ",".join(hosts)
    from watchwire_mcp import mcpcall

    def bearer():
        value = token()
        if not isinstance(value, str) or not value:
            raise RuntimeError("admin token unavailable")
        return {"Authorization": "Bearer " + value}

    mcpcall._bearer = bearer


class Poller:
    def __init__(self, store, send, clock=time.time, engine=None, watch=None, call_for=None,
                 chat_client=None, beat=None):
        self.store = store
        self.send = send
        self.clock = clock
        self.beat = beat or (lambda: None)  # told each time the loop moves on
        self.moved = time.monotonic()  # when the loop last moved, failed rounds too: health.end_if_stuck reads it
        if engine is None:
            from watchwire_mcp import engine as engine
        if watch is None:
            from watchwire_mcp import watch as watch
        self.engine = engine
        self.watch = watch
        self.call_for = watch.watch_call if call_for is None else call_for
        if chat_client is None:
            def chat_client():
                from watchwire_mcp import mcpcall
                return mcpcall.client_for("az-teams-mcp")
        self.chat_client = chat_client
        self.last = {}
        self.fails = {}
        self.seen = {}
        self.recent = {}
        self.floor = config.timer_floor()
        self.timer_tried = {}  # wid -> when a due timer last failed to reach its owner
        self._client = None
        self._client_lock = threading.Lock()
        self._chat_pool = concurrent.futures.ThreadPoolExecutor(CHAT_READERS, "watchwire-chat")
        self._record_pool = concurrent.futures.ThreadPoolExecutor(RECORD_READERS, "watchwire-record")
        self._flying = {}  # wid -> (the watch as it was when the read started, the read)

    def _read_record(self, wid, watch, now):
        return self.engine.poll_watches({wid: watch}, self.call_for, now, self.last,
                                        transient=self.watch.watch_transient, fails=self.fails)

    def _read_chat(self, wid, opts):
        """(lines, cursors) for one chat. A failed read gives none and is read again from the cursor."""
        client = None
        try:
            with self._client_lock:
                if self._client is None:
                    self._client = self.chat_client()
                client = self._client
            return self.watch.poll_once(client, opts, seen=self.seen, gap=0, recent=self.recent), []
        except Exception as exc:
            with self._client_lock:
                if self._client is client:
                    self._client = None
            self.seen.pop(wid, None)
            self.recent.pop(wid, None)
            log.warning("chat read failed: wid=%s error=%s", wid, type(exc).__name__)
            return [], []

    def _collect(self, live, started):
        """The lines and cursors of every finished read. Waits ROUND_SECONDS at most, and only for the reads
        this round started, so one that hangs delays a single round."""
        concurrent.futures.wait([self._flying[wid][1] for wid in started], timeout=ROUND_SECONDS)
        lines, cursors = [], []
        for wid in sorted(self._flying, key=lambda w: (self._flying[w][0]["source"] == "chat", w)):
            asked, read = self._flying[wid]
            if not read.done():
                continue
            del self._flying[wid]
            now_held = live.get(wid)
            if now_held is None or any(now_held[key] != asked[key] for key in ("source", "target", "owner")):
                # Removed or replaced while it was read: the answer belongs to a watch that is gone.
                for table in (self.last, self.fails, self.seen, self.recent):
                    table.pop(wid, None)
                continue
            try:
                got_lines, got_cursors = read.result()
            except Exception as exc:
                log.warning("read failed: wid=%s error=%s", wid, type(exc).__name__)
                continue
            lines.extend(got_lines)
            cursors.extend(got_cursors)
        if self._flying:
            log.warning("reads still going after %d s: %s", ROUND_SECONDS, " ".join(sorted(self._flying)))
        return lines, cursors

    def _timers(self, timers, woken, now):
        """What this round's timers say: (lines, cursors, due). woken holds the watches that have a line already:
        a timer that one of them resets stays silent. due is wid -> the due time a sent wake answers."""
        lines, cursors, due = [], [], {}
        for wid in [wid for wid in self.timer_tried if wid not in timers]:
            del self.timer_tried[wid]
        for wid in sorted(timers):
            held, state = timers[wid], timers[wid]["cursor"]
            tried = self.timer_tried.get(wid)
            if tried is not None and now - tried < TIMER_RETRY_SECONDS:
                continue
            try:
                target = held["target"]
                if held["expires"] is not None and now >= held["expires"]:
                    lines.append("EXPIRED %s src=timer :: watch ended at its end time" % wid)
                    cursors.append("CURSOR %s %s" % (wid, self.engine.encode({"closed": True})))
                    due[wid] = None
                elif now < state["next"] or woken.intersection(target.get("reset_by") or ()):
                    continue
                elif timer.passes_over(target, state):
                    self._change_timer(wid, state["next"], lambda s: timer.passed_over(target, s, now))
                else:
                    lines.append("NEW %s src=timer :: %s" % (wid, timer.line(target, state, now, self.floor)))
                    due[wid] = state["next"]
            except Exception as exc:
                log.warning("timer unusable, stopping: wid=%s error=%s", wid, type(exc).__name__)
                lines.append("STOPPED %s src=timer :: timer unusable (%s), re-add it" % (wid, type(exc).__name__))
                cursors.append("CURSOR %s %s" % (wid, self.engine.encode({"stopped": "bad target"})))
                due[wid] = None
        return lines, cursors, due

    def _change_timer(self, wid, seen, change):
        """Apply change to a timer's schedule. When the owner moved it since this round read it, only the tick
        is counted and the owner's own time stays."""
        def merged(state):
            after = change(state)
            if seen is not None and state["next"] != seen:
                return state if after is None else dict(after, next=state["next"])
            return after
        try:
            self.store.change_cursor(wid, merged)
        except KeyError as exc:
            log.debug("%s skipped %s", "_change_timer", type(exc).__name__)
            pass

    @staticmethod
    def _end_once(group, live):
        """Add the end of each once watch that has a wake in this group, as a line and a cursor. A line about
        the reading itself, such as a call that fails, does not end it: the owner still waits for the change."""
        held = {wid for wid, payload in group["cursors"] if payload.get("health")}
        ended = {wid_of(line) for line in group["lines"] if line.startswith(("CLOSED ", "EXPIRED ", "STOPPED "))}
        for wid in sorted(group["wids"] - held - ended):
            if live[wid].get("once"):
                group["lines"].append("CLOSED %s src=%s :: ended after its first wake, as asked"
                                      % (wid, live[wid]["source"]))
                group["cursors"].append((wid, {"closed": True}))

    def step(self):
        now = int(self.clock())
        live = self.store.poll_set()
        for table in (self.last, self.fails, self.seen, self.recent):
            for wid in [wid for wid in list(table) if wid not in live and wid not in self._flying]:
                table.pop(wid, None)
        adapter = {wid: w for wid, w in live.items() if w["source"] not in ("chat", "timer")}
        timers = {wid: w for wid, w in live.items() if w["source"] == "timer"}
        chat = {wid: w for wid, w in live.items() if w["source"] == "chat"}
        lines, cursors, started = [], [], []
        for wid in sorted(adapter):
            if wid in self._flying:
                continue
            if adapter[wid]["source"] in INLINE_SOURCES:
                got_lines, got_cursors = self._read_record(wid, adapter[wid], now)
                lines.extend(got_lines)
                cursors.extend(got_cursors)
            else:
                self._flying[wid] = (adapter[wid], self._record_pool.submit(
                    self._read_record, wid, adapter[wid], now))
                started.append(wid)
        for wid in sorted(chat):
            if wid in self._flying:
                continue
            expires = chat[wid]["expires"]
            if expires is not None and now >= expires:
                lines.append("EXPIRED %s src=chat :: watch ended at its end time" % wid)
                cursors.append("CURSOR %s %s" % (wid, self.engine.encode({"closed": True})))
                continue
            cursor = chat[wid]["cursor"]
            target = chat[wid]["target"]
            if cursor is None:
                self.store.apply_cursor(wid, {"cursor": {"last_seen_ms": now * 1000}})
                self.last[wid] = now
                continue
            try:
                gap = int(target.get("poll_seconds", CHAT_POLL_SECONDS))
                cfg = {"id": target["id"], "last_seen_ms": cursor["last_seen_ms"]}
                cfg.update({key: target[key] for key in CHAT_FIELDS if key in target})
                opts = self.watch.options({"chats": {wid: cfg},
                                           "operator_ids": target.get("operator_ids", [])})
            except Exception as exc:
                # A stored target the poller cannot parse stops its own watch and tells its owner;
                # it never stops the round for every other watch.
                log.warning("chat target unusable, stopping: wid=%s error=%s", wid,
                            type(exc).__name__)
                lines.append("STOPPED %s src=chat :: target unusable (%s), re-add it"
                             % (wid, type(exc).__name__))
                cursors.append("CURSOR %s %s" % (wid, self.engine.encode(
                    {"cursor": cursor, "stopped": "bad target"})))
                continue
            if wid in self.last and now - self.last[wid] < gap:
                continue
            self.last[wid] = now
            self._flying[wid] = (chat[wid], self._chat_pool.submit(self._read_chat, wid, opts))
            started.append(wid)
        got_lines, got_cursors = self._collect(live, started)
        lines.extend(got_lines)
        cursors.extend(got_cursors)
        got_lines, got_cursors, due = self._timers(timers, {wid_of(line) for line in lines}, now)
        lines.extend(got_lines)
        cursors.extend(got_cursors)

        groups = {}
        dropped = 0
        for line in lines:
            wid = wid_of(line)
            if wid is None or wid not in live:
                dropped += 1
                continue
            group = groups.setdefault(live[wid]["owner"],
                                      {"lines": [], "wids": set(), "cursors": []})
            group["lines"].append(line)
            group["wids"].add(wid)
        for cursor in cursors:
            try:
                _, wid, encoded = cursor.split(" ", 2)
                payload = self.engine.decode(encoded)
            except Exception:
                dropped += 1
                continue
            if wid not in live:
                dropped += 1
                continue
            group = groups.setdefault(live[wid]["owner"],
                                      {"lines": [], "wids": set(), "cursors": []})
            group["cursors"].append((wid, payload))
        if dropped:
            log.warning("unattributed report lines or cursors: %d", dropped)

        sent_owners = []
        for owner in sorted(groups):
            group = groups[owner]
            self._end_once(group, live)
            told = {wid: live[wid].get("instructions") for wid in group["wids"]}
            body = wake.wake_body(group["lines"], told) if group["lines"] else None
            ok = True if body is None else self.send(owner, body)
            self.beat()  # a round with many slow wakes is slow, not stuck
            self.moved = time.monotonic()
            if not ok:
                for wid in group["wids"]:
                    self.last.pop(wid, None)
                    self.seen.pop(wid, None)
                    self.recent.pop(wid, None)
                    if wid in due:
                        self.timer_tried[wid] = now
                continue
            if body is not None:
                sent_owners.append(owner)
            for wid in sorted(group["wids"]):
                self.timer_tried.pop(wid, None)
                if due.get(wid) is not None:
                    target = timers[wid]["target"]
                    self._change_timer(wid, due[wid], lambda s, t=target: timer.fired(t, s, now, self.floor))
            for wid, held in timers.items():
                if held["owner"] == owner and group["wids"].intersection(held["target"].get("reset_by") or ()):
                    self._change_timer(wid, None, lambda s, t=held["target"]: timer.pushed(t, s, now))
            for wid, payload in group["cursors"]:
                try:
                    self.store.apply_cursor(wid, payload)
                except KeyError:
                    pass
            for wid in sorted(group["wids"]):
                events = [(line.split(" ", 1)[0], mask(line)) for line in group["lines"]
                          if wid_of(line) == wid]
                try:
                    self.store.record_events(wid, events, now)
                except KeyError:
                    pass

        for wid in sorted(chat):
            cursor = chat[wid]["cursor"]
            if cursor is None or wid not in self.seen or wid in self._flying:
                continue
            if self.seen[wid] <= cursor["last_seen_ms"]:
                continue
            try:
                self.store.apply_cursor(wid, {"cursor": {"last_seen_ms": self.seen[wid]}})
            except KeyError:
                pass
        return sorted(sent_owners)

    def run(self, stop, tick=15):
        self.beat()
        while not stop.is_set():
            self.moved = time.monotonic()
            config.check_log_switch()  # a level flip in the switch file applies to each tick
            try:
                self.step()
                self.beat()  # not after a failed round: a loop that only fails must go red
            except Exception as exc:
                log.warning("poll step failed: %s", type(exc).__name__)
            stop.wait(tick)
        for pool in (self._chat_pool, self._record_pool):
            pool.shutdown(wait=False, cancel_futures=True)
