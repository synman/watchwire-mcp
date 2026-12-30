"""Health check for a container: `python -m watchwire_mcp.health` exits 0 only when both halves work.

The web half must answer a plain GET on /mcp with 405 or 406. The poll loop must have beaten within
BEAT_LIMIT_SECONDS. The loop runs in a thread of its own, so the web half can answer long after it has died.
"""

import logging
import os
import sys
import time
import urllib.error
import urllib.request

from watchwire_mcp import config

log = logging.getLogger("watchwire_mcp.health")
# The longest gap in a working loop is about 45 s: one collect of 10 s, one wake of 20 s, one tick of 15 s.
BEAT_LIMIT_SECONDS = 300
HTTP_SECONDS = 3


def beat_path():
    return config.db_path() + ".beat"


def beat():
    """Say the poll loop is moving. A beat that cannot be written never stops the loop: the check goes red."""
    try:
        with open(beat_path(), "w", encoding="utf-8") as fh:
            fh.write("beat\n")
    except OSError as exc:
        log.warning("poll beat not written: %s", type(exc).__name__)


def poller_fault(clock=time.time):
    """Why the poll loop counts as stopped, or None."""
    try:
        age = clock() - os.stat(beat_path()).st_mtime
    except OSError as exc:
        log.debug("beat file unread: %s", type(exc).__name__)
        return "poll loop: no beat file (%s)" % type(exc).__name__
    if abs(age) > BEAT_LIMIT_SECONDS:
        return "poll loop: last beat %d s ago, limit %d s" % (age, BEAT_LIMIT_SECONDS)
    return None


def http_fault():
    """Why the web half counts as down, or None. It is asked on loopback, past any proxy setting."""
    log.debug("asking /mcp on port %d", config.port())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open("http://127.0.0.1:%d/mcp" % config.port(), timeout=HTTP_SECONDS) as answer:
            return "http: status %d" % answer.status
    except urllib.error.HTTPError as exc:
        log.debug("answered %d", exc.code)
        return None if exc.code in (405, 406) else "http: status %d" % exc.code
    except (OSError, ValueError) as exc:
        log.debug("no answer: %s", type(exc).__name__)
        return "http: %s" % type(exc).__name__


def main():
    config.setup_logging()
    faults = [fault for fault in (http_fault(), poller_fault()) if fault]
    if faults:
        log.warning("unhealthy: %s", "; ".join(faults))
        return 1
    log.info("healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
