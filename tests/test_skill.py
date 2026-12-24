"""The watching skill: served on mcp 2.x with PyYAML, named by the instructions, and true to the code.

Each test runs on whichever mcp SDK the interpreter has. Where the two SDKs differ, the test asserts the
outcome each one really gives; no test is skipped by SDK version.
"""
import asyncio
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile

import pytest
from starlette.testclient import TestClient

import sdk_names
from watchwire_mcp import checks, config, sdk, server
from watchwire_mcp.store import EVENT_CAP, SOURCES, Store

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL_PATH = os.path.join(APP_DIR, "watchwire_mcp", "skills", "watching", "SKILL.md")
HOST = "watch.example.test"
TOKEN = "test-token-" + "3" * 21
TOKEN_HASH = hashlib.sha256(TOKEN.encode("utf-8")).hexdigest()
LONG_HOSTS = ("alpha-long-hostname-01", "beta-long-hostname-02", "gamma-long-hostname-03", "delta-long-hostname-04")
PLACEHOLDER_HOSTS = {"host", "host-a"}
ACCEPT = "application/json, text/event-stream"
# What pip prints when it cannot reach an index for the build backend.
NO_INDEX_MARKS = ("No matching distribution found for setuptools", "Could not find a version that satisfies")


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "w.db"))


@pytest.fixture
def served_host(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", HOST)


def skill_text():
    with open(SKILL_PATH, encoding="utf-8") as fh:
        return fh.read()


def serving_source():
    paths = glob.glob(os.path.join(APP_DIR, "watchwire_mcp", "**", "*.py"), recursive=True)
    return "\n".join(open(path, encoding="utf-8").read() for path in paths)


def rpc(client, method, params, request_id=1):
    headers = {"Accept": ACCEPT, "Host": HOST, "MCP-Protocol-Version": "2025-03-26"}
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    return client.post("/mcp", json=body, headers=headers)


def reply(answer):
    """The JSON-RPC message in an answer, whether it came as JSON or as one event-stream message."""
    if answer.headers["content-type"].startswith("text/event-stream"):
        data = [line[5:].strip() for line in answer.text.splitlines() if line.startswith("data:")]
        return json.loads(data[-1])
    return answer.json()


def test_the_skill_is_served_on_2x_and_absent_on_1x(store, served_host):
    app = server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH))
    with TestClient(app) as client:
        listed = rpc(client, "resources/list", {})
        read = rpc(client, "resources/read", {"uri": "skill://watching/SKILL.md"})
    if sdk.SDK_MAJOR == 2:
        assert "skill://watching/SKILL.md" in listed.text
        assert reply(read)["result"]["contents"][0]["text"] == skill_text()
    else:
        assert "skill://" not in listed.text


def test_without_the_skills_extension_the_server_starts_and_says_why(store, caplog, monkeypatch):
    monkeypatch.setitem(sys.modules, "mcp.extensions.skills.server", None)
    mcp = server.build_server(store)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("skills are not served: ")]
    assert len(lines) == 1, lines
    lines = ["watchwire-mcp: " + lines[0]]
    expected = "mcp 1.x has no skills extension" if sdk.SDK_MAJOR == 1 else "None in sys.modules"
    assert expected in lines[0]
    assert not sdk.skills_served()
    assert "skill://" not in mcp.instructions
    assert sorted(sdk.registered_tools(mcp)) == sorted(sdk.registered_tools(server.build_server(store)))


def test_instructions_with_long_hosts_fit_and_name_the_skill(monkeypatch):
    monkeypatch.setattr(config, "HOSTS", LONG_HOSTS)
    text = server.instructions()
    assert len(text) <= 1950, len(text)
    if sdk.SDK_MAJOR == 2:
        assert "watching" in text and "skill://watching/SKILL.md" in text
        assert text.endswith(server.SKILL_FALLBACK)
    else:
        assert "skill://" not in text


def test_every_backticked_name_and_phrase_exists_in_the_serving_source():
    tokens = [span for span in re.findall(r"`([^`\n]+)`", skill_text())
              if re.fullmatch(r"[a-z][a-z0-9_]*", span) or " " in span]
    assert len(tokens) >= 25, len(tokens)
    source = serving_source()
    # A whole-name match: a name cut short in the skill must not pass as part of a longer one in the source.
    missing = [token for token in tokens
               if not re.search(r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])", source)]
    assert missing == []


def test_every_check_kind_and_source_is_named_in_the_skill():
    text = skill_text()
    assert [kind for kind in checks.KINDS if "`%s`" % kind not in text] == []
    assert [source for source in SOURCES if "`%s`" % source not in text] == []


def test_the_skill_is_short_and_names_no_private_fact():
    lines = skill_text().splitlines()
    assert len(lines) <= 150, len(lines)
    assert lines[0] == "---" and "name: watching" in lines[1:4]
    for line in lines:
        assert "/Users/" not in line and "10." not in line, line
        for host in re.findall(r"@([A-Za-z0-9][A-Za-z0-9.-]*)", line):
            assert host in PLACEHOLDER_HOSTS, line


def test_package_data_covers_every_skill_file():
    import fnmatch
    import tomllib
    with open(os.path.join(APP_DIR, "pyproject.toml"), "rb") as fh:
        patterns = tomllib.load(fh)["tool"]["setuptools"]["package-data"]["watchwire_mcp"]
    package = os.path.join(APP_DIR, "watchwire_mcp")
    files = [os.path.relpath(path, package) for path in
             glob.glob(os.path.join(package, "skills", "**", "*"), recursive=True) if os.path.isfile(path)]
    assert "skills/watching/SKILL.md" in files
    assert [name for name in files if not any(fnmatch.fnmatch(name, pattern) for pattern in patterns)] == []


def test_the_wheel_ships_the_skill(tmp_path):
    """Builds the wheel the way an install does. pip fetches the build backend, so with no package index
    in reach the build cannot start and the test is skipped; test_package_data_covers_every_skill_file still runs."""
    src = tmp_path / "src"
    src.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy(os.path.join(APP_DIR, name), str(src))
    shutil.copytree(os.path.join(APP_DIR, "watchwire_mcp"), str(src / "watchwire_mcp"),
                    ignore=shutil.ignore_patterns("__pycache__"))
    out = tmp_path / "out"
    done = subprocess.run([sys.executable, "-m", "pip", "wheel", str(src), "--no-deps", "-w", str(out)],
                          capture_output=True, text=True, timeout=110)
    if done.returncode != 0 and any(mark in done.stderr for mark in NO_INDEX_MARKS):
        pytest.skip("no package index in reach, so pip could not fetch the build backend")
    assert done.returncode == 0, done.stderr[-2000:]
    wheels = glob.glob(os.path.join(str(out), "watchwire_mcp-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as archive:
        assert "watchwire_mcp/skills/watching/SKILL.md" in archive.namelist()


def test_no_tool_text_or_instruction_points_at_a_repo_doc(store):
    tools = asyncio.run(server.build_server(store).list_tools())
    blob = json.dumps([server.instructions()] + [t.description for t in tools]
                      + [sdk_names.schema(t) for t in tools])
    assert "docs/sop-monitor-a-process.md" not in blob
    assert "docs/operators-guide.md" not in blob


def test_the_event_cap_in_the_skill_is_the_code_value():
    assert re.findall(r"keeps the newest (\d+) events per watch", skill_text()) == [str(EVENT_CAP)]


def test_the_phrases_cut_from_the_instructions_are_said_in_the_skill():
    text = skill_text()
    assert "instead of polling the source yourself" in text
    assert "`watch_now`, which shows what a watch sees now" in text
