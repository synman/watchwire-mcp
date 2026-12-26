"""SQLite store for watchwire-mcp: watches, their cursors, and a bounded event log per watch."""

import logging
import contextlib
import json
import os
import sqlite3
import time
from datetime import datetime, timezone

from watchwire_mcp import config

SOURCES = ("aem_pipeline", "akamai_activation", "azure", "chat", "crashlytics", "github",
           "http_probe",
           "jira", "kb", "mail", "mcp", "presence", "process", "servicenow", "smoke_pack", "snow_approvals", "stash",
           "timer", "venafi_certificate")

SCHEMA = """
CREATE TABLE IF NOT EXISTS watches(
    id TEXT PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL, owner TEXT NOT NULL,
    expires INTEGER, cursor TEXT, closed INTEGER NOT NULL DEFAULT 0, stopped TEXT,
    created INTEGER NOT NULL, instructions TEXT, once INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, watch_id TEXT NOT NULL, ts INTEGER NOT NULL,
    kind TEXT NOT NULL, summary TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_watch ON events(watch_id, seq);
CREATE TABLE IF NOT EXISTS reports(node TEXT PRIMARY KEY, report TEXT NOT NULL, received INTEGER NOT NULL);
"""

WATCH_SQL = ("SELECT w.*, (SELECT MAX(ts) FROM events e WHERE e.watch_id = w.id) AS last_event_at "
             "FROM watches w")
STATE_SQL = {
    "active": "w.stopped IS NULL AND w.closed = 0",
    "closed": "w.stopped IS NULL AND w.closed = 1",
    "stopped": "w.stopped IS NOT NULL",
    "all": "1",
}
EVENT_CAP = 200
SUMMARY_CAP = 300
WAL_TRIES = 100
WAL_PAUSE_S = 0.05


log = logging.getLogger(__name__)


def _clock(now):
    return int(time.time()) if now is None else now


MAX_DAYS = 3650


def expiry(days, now):
    """The end time of a watch that runs for days from now, at most MAX_DAYS. Raises ValueError."""
    if isinstance(days, bool) or not isinstance(days, (int, float)) or not 0 < days <= MAX_DAYS:
        raise ValueError("days must be a positive number of at most %d: %s" % (MAX_DAYS, days))
    return now + int(days * 86400)


def _dump(value):
    return None if value is None else json.dumps(value)


def _watch(row):
    return {
        "id": row["id"],
        "source": row["source"],
        "target": json.loads(row["target"]),
        "owner": row["owner"],
        "expires": row["expires"],
        "cursor": None if row["cursor"] is None else json.loads(row["cursor"]),
        "closed": bool(row["closed"]),
        "stopped": row["stopped"],
        "created": row["created"],
        "last_event_at": row["last_event_at"],
        "instructions": row["instructions"],
        "once": bool(row["once"]),
    }


def _use_wal(conn):
    """Switch the store to WAL, trying again while another first open holds it.

    SQLite answers this one statement "database is locked" at once: the connection's timeout does not cover it."""
    for tries_left in reversed(range(WAL_TRIES)):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as error:
            if "locked" not in str(error) or not tries_left:
                raise
            log.debug("store held by another open at the WAL switch, tries left: %d", tries_left)
            time.sleep(WAL_PAUSE_S)


class Store:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            # A store made before a column existed keeps its rows; older code ignores the column.
            held = {row["name"] for row in c.execute("PRAGMA table_info(watches)")}
            for column, kind in (("instructions", "TEXT"), ("once", "INTEGER NOT NULL DEFAULT 0")):
                if column not in held:
                    c.execute("ALTER TABLE watches ADD COLUMN %s %s" % (column, kind))
                    log.info("store column added: watches.%s", column)
            _use_wal(c)

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def add(self, watch_id, source, target, owner, days=None, now=None, instructions=None,
            cursor=None, expires=None, once=False):
        now = _clock(now)
        # One connection and one write transaction: the existence check and the insert cannot interleave.
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM watches WHERE id = ?", (watch_id,)).fetchone():
                raise ValueError("watch already exists: %s" % watch_id)
            if source not in SOURCES:
                raise ValueError("unknown source: %s" % source)
            if not config.owner_host_ok(owner):
                raise ValueError(config.owner_refusal(owner))
            if not isinstance(target, dict):
                raise ValueError("target must be a JSON object")
            if source == "chat":
                if not isinstance(target.get("id"), str) or not target["id"]:
                    raise ValueError("chat target needs id")
            if days is not None:
                expires = expiry(days, now)
            c.execute("INSERT INTO watches(id, source, target, owner, expires, cursor, closed, "
                      "stopped, created, instructions, once) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?)",
                      (watch_id, source, json.dumps(target), owner, expires, _dump(cursor), now,
                       instructions, int(once)))
        return self.get(watch_id)

    def edit(self, watch_id, owner, changes):
        """Set instructions, expires or once on an active watch and leave its cursor alone. Raises KeyError
        when the owner holds no active watch by that id."""
        if not changes or set(changes) - {"instructions", "expires", "once"}:
            raise ValueError("an edit sets instructions, expires or once")
        names = sorted(changes)
        with self._conn() as c:
            done = c.execute("UPDATE watches SET %s WHERE id = ? AND owner = ? AND closed = 0 AND stopped IS NULL"
                             % ", ".join(name + " = ?" for name in names),
                             (*(changes[name] for name in names), watch_id, owner))
            if done.rowcount != 1:
                raise KeyError(watch_id)
        return self.get(watch_id)

    def get(self, watch_id):
        with self._conn() as c:
            row = c.execute(WATCH_SQL + " WHERE w.id = ?", (watch_id,)).fetchone()
        if row is None:
            raise KeyError(watch_id)
        return _watch(row)

    def remove(self, watch_id, owner):
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT owner FROM watches WHERE id = ?", (watch_id,)).fetchone()
            if row is None:
                raise KeyError(watch_id)
            if row["owner"] != owner:
                raise PermissionError("owner does not match: %s" % watch_id)
            c.execute("DELETE FROM events WHERE watch_id = ?", (watch_id,))
            c.execute("DELETE FROM watches WHERE id = ?", (watch_id,))

    def list(self, owner, state="active", limit=50, now=None):
        # now is accepted for the clock convention; expiry does not change state (the engine closes it).
        if state not in STATE_SQL:
            raise ValueError("bad state: %s" % state)
        with self._conn() as c:
            rows = c.execute(WATCH_SQL + " WHERE w.owner = ? AND " + STATE_SQL[state]
                             + " ORDER BY w.id LIMIT ?", (owner, limit)).fetchall()
        return [_watch(row) for row in rows]

    def poll_set(self):
        with self._conn() as c:
            rows = c.execute(WATCH_SQL + " WHERE w.closed = 0 AND w.stopped IS NULL "
                             "ORDER BY w.id").fetchall()
        return {w["id"]: {"source": w["source"], "target": w["target"], "owner": w["owner"],
                          "expires": w["expires"], "cursor": w["cursor"], "closed": False,
                          "stopped": None, "instructions": w["instructions"], "once": w["once"]}
                for w in map(_watch, rows)}

    def apply_cursor(self, watch_id, payload):
        sets, args = [], []
        if "cursor" in payload:
            sets.append("cursor = ?")
            args.append(_dump(payload["cursor"]))
        if payload.get("closed"):
            sets.append("closed = 1")
        if "stopped" in payload:
            sets.append("stopped = ?")
            args.append(payload["stopped"])
        with self._conn() as c:
            if c.execute("SELECT 1 FROM watches WHERE id = ?", (watch_id,)).fetchone() is None:
                raise KeyError(watch_id)
            if sets:
                c.execute("UPDATE watches SET %s WHERE id = ?" % ", ".join(sets),
                          (*args, watch_id))

    def change_cursor(self, watch_id, change):
        """Replace an active watch's cursor by change(cursor), read and written as one step, so a tool call and
        the poller never undo each other. change returning None closes the watch. Raises KeyError."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT cursor FROM watches WHERE id = ? AND closed = 0 AND stopped IS NULL",
                            (watch_id,)).fetchone()
            if row is None:
                raise KeyError(watch_id)
            after = change(json.loads(row["cursor"]))
            if after is None:
                c.execute("UPDATE watches SET closed = 1 WHERE id = ?", (watch_id,))
            else:
                c.execute("UPDATE watches SET cursor = ? WHERE id = ?", (_dump(after), watch_id))
        return after

    def change_target(self, watch_id, change):
        """Replace an active watch's target and cursor by change(target, cursor), read and written as one step.
        change returning None leaves the watch as it is. Returns True when it changed. Raises KeyError."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT target, cursor FROM watches WHERE id = ? AND closed = 0 AND stopped IS NULL",
                            (watch_id,)).fetchone()
            if row is None:
                raise KeyError(watch_id)
            after = change(json.loads(row["target"]), json.loads(row["cursor"]))
            if after is not None:
                c.execute("UPDATE watches SET target = ?, cursor = ? WHERE id = ?",
                          (_dump(after[0]), _dump(after[1]), watch_id))
        return after is not None

    def record_events(self, watch_id, events, now=None):
        now = _clock(now)
        with self._conn() as c:
            c.executemany("INSERT INTO events(watch_id, ts, kind, summary) VALUES (?, ?, ?, ?)",
                          [(watch_id, now, kind, summary[:SUMMARY_CAP])
                           for kind, summary in events])
            c.execute("DELETE FROM events WHERE watch_id = ? AND seq NOT IN ("
                      "SELECT seq FROM events WHERE watch_id = ? ORDER BY seq DESC LIMIT ?)",
                      (watch_id, watch_id, EVENT_CAP))
        return len(events)

    def events(self, watch_id, since=0, limit=20):
        with self._conn() as c:
            if c.execute("SELECT 1 FROM watches WHERE id = ?", (watch_id,)).fetchone() is None:
                raise KeyError(watch_id)
            rows = c.execute("SELECT seq, ts, kind, summary FROM events "
                             "WHERE watch_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                             (watch_id, since, limit + 1)).fetchall()
        truncated = len(rows) > limit
        events = [{"seq": r["seq"], "ts": r["ts"], "kind": r["kind"], "summary": r["summary"]}
                  for r in rows[:limit]]
        next_seq = events[-1]["seq"] if events else since
        return {"events": events, "next_seq": next_seq, "truncated": truncated}

    def put_report(self, node, report, now=None):
        now = _clock(now)
        with self._conn() as c:
            c.execute("INSERT INTO reports(node, report, received) VALUES (?, ?, ?) "
                      "ON CONFLICT(node) DO UPDATE SET report = excluded.report, "
                      "received = excluded.received",
                      (node, json.dumps(report, sort_keys=True), now))
        return now

    def get_report(self, node, now=None):
        now = _clock(now)
        with self._conn() as c:
            row = c.execute("SELECT report, received FROM reports WHERE node = ?",
                            (node,)).fetchone()
        if row is None:
            return None
        return {"report": json.loads(row["report"]), "received": row["received"],
                "age": now - row["received"]}

    def node_checks(self, node, now=None):
        now = _clock(now)
        with self._conn() as c:
            rows = c.execute("SELECT id, target FROM watches WHERE source = 'process' "
                             "AND closed = 0 AND stopped IS NULL "
                             "AND (expires IS NULL OR expires > ?) ORDER BY id", (now,)).fetchall()
        by_name = {}
        for row in rows:
            target = json.loads(row["target"])
            if target.get("node") != node:
                continue
            for check in target.get("checks", []):
                by_name.setdefault(check["name"], check)
        return [by_name[name] for name in sorted(by_name)]

    def backup(self, dest_dir, keep=7):
        os.makedirs(dest_dir, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = os.path.join(dest_dir, "watchwire-%s.db" % stamp)
        with self._conn() as src, contextlib.closing(sqlite3.connect(dest)) as dst:
            src.backup(dst)
        names = sorted(n for n in os.listdir(dest_dir)
                       if n.startswith("watchwire-") and n.endswith(".db"))
        for name in names[:max(0, len(names) - keep)]:
            os.remove(os.path.join(dest_dir, name))
        log.info("backup written pruned=%d", max(0, len(names) - keep))
        return dest
