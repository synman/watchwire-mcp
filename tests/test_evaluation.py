"""The evaluation's answers match what the read tools return on its fixed data."""

import importlib.util
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REVIEWER, BUILDER = "reviewer@node-a", "builder@node-b"


def test_the_ten_answers_come_from_the_read_tools(tmp_path):
    spec = importlib.util.spec_from_file_location("evaluation_serve", os.path.join(APP, "evaluations", "serve.py"))
    serve = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(serve)
    mcp = serve.server.build_server(serve.seed(str(tmp_path / "w.db")))

    def tool(name, *args, **kwargs):
        return mcp._tool_manager.get_tool(name).fn(*args, **kwargs)

    def watches(owner, state):
        return {w["id"]: w for w in tool("watch_list", owner, state=state)["watches"]}

    def events(wid):
        return tool("watch_events", wid)["events"]

    (chat_id, chat), = watches(REVIEWER, "active").items()
    (stopped,) = watches(REVIEWER, "stopped").values()
    (closed_id,) = watches(BUILDER, "closed")
    building = watches(BUILDER, "all")
    approved = [e["summary"] for e in events(closed_id) if "approved by " in e["summary"]][0]
    down, up = events("nightly-jobs")
    worked_out = [
        chat["instructions"].split("in topic ")[1].split(".")[0],
        chat_id,
        stopped["stopped"],
        datetime.fromtimestamp(chat["expires"], timezone.utc).strftime("%Y-%m-%d"),
        str(sum("Please review" in e["summary"] for e in events(chat_id))),
        approved.rsplit(" ", 1)[1],
        str((up["ts"] - down["ts"]) // 60),
        str(building["nightly-jobs"]["target"]["stale_after"]),
        str(sum(w["instructions"] is None for w in building.values())),
        building["release-notes"]["instructions"].split("any ")[1].split(" ")[0],
    ]
    root = ET.parse(os.path.join(APP, "evaluations", "watchwire-mcp.xml")).getroot()
    assert [pair.findtext("answer") for pair in root.findall("qa_pair")] == worked_out
    assert len(worked_out) == 10
