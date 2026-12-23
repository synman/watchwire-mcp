"""Serve the watchwire tools over stdio on a throwaway store with fixed watches, for the evaluation.

Usage: python evaluations/serve.py

No poller runs, so no source is read and no wake is sent. The store is a new temporary directory and
is deleted at exit. evaluations/watchwire-mcp.xml holds the questions and answers for this data.
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ["WATCHWIRE_HOSTS"] = "node-a,node-b"

from watchwire_mcp import server  # noqa: E402
from watchwire_mcp.store import Store  # noqa: E402

START = 1767225600  # 2026-01-01 00:00:00 UTC
NODE_A = "node-a"
NODE_B = "node-b"
CHAT = {"id": "19:reviews@thread.v2"}
WATCHES = [
    ("review-chat", "chat", CHAT, "reviewer@" + NODE_A, 14,
     "A message with no pull request link needs nothing: close the wake.\n"
     "Otherwise follow the procedure in topic release-review-steps.\n"
     "Report to the operator in this session. Do not post in the chat."),
    ("review-chat-old", "chat", CHAT, "reviewer@" + NODE_A, 1, None),
    ("ops-41", "jira", {"key": "OPS-41"}, "reviewer@" + NODE_A, None, None),
    ("release-notes", "github", {"repo": "example/widgets", "kind": "release"}, "builder@" + NODE_B, None,
     "Read the notes, then list any breaking change."),
    ("widgets-pr-7", "github", {"repo": "example/widgets", "pr": 7}, "builder@" + NODE_B, None, None),
    ("nightly-jobs", "process", {"node": NODE_B, "stale_after": 600, "checks": [
        {"name": "backup", "kind": "heartbeat_file", "path": "~/state/backup.ok", "max_age": 90000},
        {"name": "indexer", "kind": "process", "match": "indexer --serve"}]}, "builder@" + NODE_B, None, None),
]
EVENTS = [
    ("review-chat", 3600, "NEW review-chat id=1 :: Please review example/widgets pull 7"),
    ("review-chat", 7200, "NEW review-chat id=2 :: Thanks all"),
    ("review-chat", 10800, "NEW review-chat id=3 :: Please review example/gadgets pull 12"),
    ("widgets-pr-7", 14400, "NEW widgets-pr-7 src=github :: approved by sam"),
    ("widgets-pr-7", 18000, "CLOSED widgets-pr-7 src=github :: merged"),
    ("nightly-jobs", 21600, "NEW nightly-jobs src=process :: Process indexer down on " + NODE_B),
    ("nightly-jobs", 22500, "NEW nightly-jobs src=process :: Process indexer up again on " + NODE_B),
]


def seed(path):
    store = Store(path)
    for wid, source, target, owner, days, instructions in WATCHES:
        store.add(wid, source, target, owner, days=days, now=START, instructions=instructions)
    for wid, after, summary in EVENTS:
        store.record_events(wid, [(summary.split(" ", 1)[0], summary)], now=START + after)
    store.apply_cursor("review-chat-old", {"closed": True})
    store.apply_cursor("widgets-pr-7", {"closed": True})
    store.apply_cursor("ops-41", {"stopped": "bad target"})
    return store


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        server.build_server(seed(os.path.join(folder, "watchwire.db"))).run()
