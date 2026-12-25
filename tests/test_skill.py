"""The served skills: served on mcp 2.x with PyYAML, named by the instructions, and true to the code.

Every folder under watchwire_mcp/skills is a skill and is found on disk, so a new one is tested with no edit here.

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
from watchwire_mcp.adapters import azure as azure_source
from watchwire_mcp.adapters import mcp as mcp_source
from watchwire_mcp.store import EVENT_CAP, SOURCES, Store

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILLS_DIR = os.path.join(APP_DIR, "watchwire_mcp", "skills")
SKILL_NAMES = sorted(name for name in os.listdir(SKILLS_DIR) if os.path.isdir(os.path.join(SKILLS_DIR, name)))
each_skill = pytest.mark.parametrize("name", SKILL_NAMES)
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


def skill_text(name="watching"):
    with open(os.path.join(SKILLS_DIR, name, "SKILL.md"), encoding="utf-8") as fh:
        return fh.read()


def test_the_skills_on_disk_are_found():
    assert len(SKILL_NAMES) >= 4 and "watching" in SKILL_NAMES, SKILL_NAMES
    assert [name for name in SKILL_NAMES if not re.fullmatch(r"[a-z][a-z0-9-]*", name)] == []


def serving_source():
    """The server package and the pusher: a skill may name a tool, a key, a check kind or a probe verb."""
    paths = (glob.glob(os.path.join(APP_DIR, "watchwire_mcp", "**", "*.py"), recursive=True)
             + glob.glob(os.path.join(APP_DIR, "pusher", "**", "*.py"), recursive=True))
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


@each_skill
def test_the_skill_is_served_on_2x_and_absent_on_1x(store, served_host, name):
    uri = "skill://%s/SKILL.md" % name
    app = server.build_http_app(server.build_server(store), server.AdminTokenGate(TOKEN_HASH))
    with TestClient(app) as client:
        listed = rpc(client, "resources/list", {})
        read = rpc(client, "resources/read", {"uri": uri})
    if sdk.SDK_MAJOR == 2:
        assert uri in listed.text
        assert reply(read)["result"]["contents"][0]["text"] == skill_text(name)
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


def test_instructions_with_long_hosts_fit_and_name_every_skill(monkeypatch):
    monkeypatch.setattr(config, "HOSTS", LONG_HOSTS)
    text = server.instructions()
    assert len(text) <= 1950, len(text)
    if sdk.SDK_MAJOR == 2:
        assert text.endswith(" " + server.SKILL_FALLBACK)
        named = re.search(r"Skills: (.*?)\. If a load is refused", server.SKILL_FALLBACK).group(1)
        assert sorted(part.split(" ")[0] for part in named.split(", ")) == SKILL_NAMES
        assert named.startswith("watching (first)")
        assert "read skill://<name>/SKILL.md as a resource" in server.SKILL_FALLBACK
    else:
        assert "skill://" not in text


@each_skill
def test_every_backticked_name_and_phrase_exists_in_the_serving_source(name):
    tokens = [span for span in re.findall(r"`([^`\n]+)`", skill_text(name))
              if re.fullmatch(r"[a-z][a-z0-9_]*", span) or " " in span]
    assert len(tokens) >= (25 if name == "watching" else 8), len(tokens)
    source = serving_source()
    # A whole-name match: a name cut short in the skill must not pass as part of a longer one in the source.
    missing = [token for token in tokens
               if not re.search(r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])", source)]
    assert missing == []


# Quoted texts the code builds from parts, so no one string in the source holds them whole.
ASSEMBLED = ("cswap list --json", "list-", "get-", "https://management.azure.com", "[cut: N more characters]",
             "more new ... than one read shows",
             "Mail search full: over 100 messages since the last read, older ones may be missed")
# Every placeholder a skill writes as a word in capitals, such as NAME or WATCH-ID. Their fixed text is checked
# piece by piece below, so a placeholder the code sends as fixed text would hide that text: the next test.
PLACEHOLDERS = ("ACTION", "ADDRESS", "AFTER", "APP", "BEFORE", "CHAT-ID", "CHECK", "DATE", "DAYS", "ERROR",
                "FAILED/TOTAL", "FIELD", "FIRST-LINE", "GUEST", "ID", "KEY", "LABEL", "LINE", "LOGIN", "N", "NAME",
                "NETWORK", "NODE", "NUMBER", "OP", "OWNER/NAME", "PREDICATE", "PROJECT/REPO", "PROPERTY", "READ",
                "RECORD", "REVIEW-STATE", "RUN", "SELECTOR", "SENDER", "SERVER/TOOL", "SHA", "SOURCE", "STATUS", "STEP",
                "SUBJECT", "TAG", "TEXT", "TIME", "TITLE", "TRIGGER", "TYPE", "URLS", "VALUE", "VERSION", "WATCH-ID")
# A placeholder is a whole word. The one exception is a version, which the code writes right after a "v".
PLACEHOLDER = re.compile(r"(?:(?<![A-Za-z0-9-])|(?<=\bv))(?:%s)(?![A-Za-z0-9-])"
                         % "|".join(sorted(map(re.escape, PLACEHOLDERS), key=len, reverse=True)))


@each_skill
def test_every_quoted_line_is_made_of_text_in_the_serving_source(name):
    """A skill quotes wake lines and refusals in double quotes, with a word in capitals such as NAME where a value
    goes. Each piece of fixed text of 4 characters or more between the values must be somewhere in the code, so an
    invented phrase fails here. It checks the pieces, not their order, so it does not prove a whole line."""
    body = re.sub(r"```.*?```", "", skill_text(name).split("\n---\n", 1)[1], flags=re.S)
    quotes = [quote for quote in re.findall(r'"([^"\n]+)"', body) if quote not in ASSEMBLED]
    assert len(quotes) >= 10, len(quotes)
    source = serving_source()
    pieces = [(quote, piece.strip(" .,;:")) for quote in quotes
              for piece in re.split(PLACEHOLDER.pattern + r"| :: |; |src=[a-z_]+", quote)]
    assert [(quote, piece) for quote, piece in pieces if len(piece) >= 4 and piece not in source] == []


def test_every_placeholder_is_used_and_none_is_fixed_text_the_code_sends():
    """A placeholder the code also sends as fixed text would hide that text from the pieces check."""
    text, source = "\n".join(skill_text(name) for name in SKILL_NAMES), serving_source()
    used = set(PLACEHOLDER.findall(text))
    assert [p for p in PLACEHOLDERS if p not in used] == []
    assert [p for p in PLACEHOLDERS if re.search(r'"%s ' % re.escape(p), source)] == []


@each_skill
def test_every_capital_word_in_a_quoted_line_is_a_placeholder_or_real_text(name):
    """A capital word that is no placeholder must be text the code sends, so an invented one fails."""
    body = re.sub(r"```.*?```", "", skill_text(name).split("\n---\n", 1)[1], flags=re.S)
    quotes = [quote for quote in re.findall(r'"([^"\n]+)"', body) if quote not in ASSEMBLED]
    source = serving_source()
    words = {word for quote in quotes for word in re.findall(r"(?<![A-Za-z0-9-])[A-Z][A-Z0-9/-]+(?![A-Za-z0-9-])", quote)}
    assert sorted(word for word in words if word not in PLACEHOLDERS and word not in source) == []


@each_skill
def test_no_served_skill_holds_an_angle_bracket_placeholder(name):
    """A client that reads a skill as markup drops <word>, so a placeholder is a word in capitals."""
    assert re.findall(r"<[A-Za-z][^>\n]*>?", skill_text(name)) == []


def test_every_check_kind_and_source_is_named_in_the_skill():
    text = skill_text()
    assert [kind for kind in checks.KINDS if "`%s`" % kind not in text] == []
    assert [source for source in SOURCES if "`%s`" % source not in text] == []


# The skill that holds each source's target keys and wake lines. watching lists all 19; these go deeper.
DEEP = {"watching": ("process", "chat", "timer"), "predicate-watches": ("mcp", "azure", "http_probe")}


def test_every_source_has_a_skill_that_holds_its_target_and_wakes():
    """A source with no section of its own in any skill is a gap: the three named skills cover six, the
    record skill must head a section for each of the rest."""
    covered = [source for sources in DEEP.values() for source in sources]
    for name, sources in DEEP.items():
        heads = re.findall(r"^## (.+)$", skill_text(name), re.M)
        assert [s for s in sources if not any(s in head.lower() for head in heads)] == [], (name, heads)
    record_heads = re.findall(r"^## ([a-z_]+)$", skill_text("record-watches"), re.M)
    assert sorted(record_heads + covered) == sorted(SOURCES)


@each_skill
def test_the_skill_is_short_and_names_no_private_fact(name):
    lines = skill_text(name).splitlines()
    assert len(lines) <= 150, len(lines)
    assert lines[0] == "---" and "name: %s" % name in lines[1:4] and lines[3] == "---"
    described = [line for line in lines[1:3] if line.startswith("description: ")]
    assert len(described) == 1 and 40 <= len(described[0]) <= 300, described
    assert "Load " in described[0], "the description says when to load the skill"
    # The front matter is YAML, read only on mcp 2.x: a plain value with ": " or " #" in it stops that server at start.
    for line in lines[1:3]:
        value = line.split(": ", 1)[1]
        assert ": " not in value and not re.search(r"\s#", value) and not value.endswith(":"), line
        assert "\t" not in line, "YAML reads a tab before # as the start of a comment, and refuses one elsewhere"
        assert re.match(r"[A-Za-z]", value), line
    for line in lines:
        assert "/Users/" not in line and "10." not in line, line
        for host in re.findall(r"@([A-Za-z0-9][A-Za-z0-9.-]*)", line):
            assert host in PLACEHOLDER_HOSTS, line


def test_the_target_description_names_the_skill_that_holds_each_source(store):
    tools = {t.name: t for t in asyncio.run(server.build_server(store).list_tools())}
    text = sdk_names.schema(tools["watch_add"])["properties"]["target"]["description"]
    assert len(text) <= 2048, len(text)
    assert set(re.findall(r"see the ([a-z-]+) skill", text)) <= set(SKILL_NAMES)
    wanted = {"process": "watching", "chat": "watching", "timer": "watching", "mcp": "predicate-watches",
              "azure": "predicate-watches", "github": "record-watches"}
    for source, skill in wanted.items():
        found = re.search(r"An? %s target is \{.*?; see the ([a-z-]+) skill" % source, text)
        assert found and found.group(1) == skill, (source, found and found.group(1))


def test_package_data_covers_every_skill_file():
    import fnmatch
    import tomllib
    with open(os.path.join(APP_DIR, "pyproject.toml"), "rb") as fh:
        patterns = tomllib.load(fh)["tool"]["setuptools"]["package-data"]["watchwire_mcp"]
    package = os.path.join(APP_DIR, "watchwire_mcp")
    files = [os.path.relpath(path, package) for path in
             glob.glob(os.path.join(package, "skills", "**", "*"), recursive=True) if os.path.isfile(path)]
    assert [name for name in SKILL_NAMES if "skills/%s/SKILL.md" % name not in files] == []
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
        shipped = archive.namelist()
        assert [name for name in SKILL_NAMES if "watchwire_mcp/skills/%s/SKILL.md" % name not in shipped] == []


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


def json_blocks(name):
    return re.findall(r"```json\n(.*?)```", skill_text(name), re.S)


def test_every_json_example_in_a_skill_passes_the_code_that_reads_it(monkeypatch):
    """A worked example is what an agent copies, so each one must pass the same validation watch_add runs."""
    sys.path.insert(0, os.path.join(APP_DIR, "pusher"))
    import watch_push
    seen = []
    for name in SKILL_NAMES:
        for block in json_blocks(name):
            example = json.loads(block)
            if "server" in example:
                monkeypatch.setattr(mcp_source, "servers", lambda: {example["server"]: "https://h.example/x"})
                mcp_source.validate(example)
                seen.append("mcp")
            elif "az" in example:
                azure_source.validate(example)
                seen.append("azure")
            elif "checks" in example:
                assert {"node", "checks"} <= set(example) <= {"node", "checks", "stale_after"}
                checks.validate_checks(example["checks"])
                seen.append("process")
            else:
                assert example and all(watch_push.valid_probe(key, argv) for key, argv in example.items()), example
                seen.append("probes")
    assert sorted(seen) == ["azure", "mcp", "probes", "process"]


def test_the_interval_bounds_in_the_predicate_skill_are_the_code_values():
    found = re.findall(r"`interval` is whole seconds from (\d+) to (\d+)\. The default is (\d+)\.",
                       skill_text("predicate-watches"))
    assert found == [(str(mcp_source.MIN_INTERVAL), str(mcp_source.MAX_INTERVAL), str(mcp_source.DEFAULT_INTERVAL))]
    # The azure section says "with the same bounds as above".
    assert (azure_source.MIN_INTERVAL, azure_source.MAX_INTERVAL, azure_source.DEFAULT_INTERVAL) == (
        mcp_source.MIN_INTERVAL, mcp_source.MAX_INTERVAL, mcp_source.DEFAULT_INTERVAL)


def names_in(text):
    return set(re.findall(r"`([a-z_]+)`", text))


def test_every_record_source_lists_its_own_target_keys():
    """Each section's Target line names every required key of that source and no optional key it lacks."""
    sections = re.split(r"^## ", skill_text("record-watches"), flags=re.M)[1:]
    checked = []
    for section in sections:
        source = section.split("\n", 1)[0].strip()
        if source not in server.SOURCE_FIELDS:
            continue
        required, optional = server.SOURCE_FIELDS[source]
        lines = [line for line in section.splitlines() if line.startswith("- Target: ")]
        assert len(lines) == 1, source
        assert set(required) <= names_in(lines[0]), (source, lines[0])
        named_optional = set(re.findall(r"Optional `([a-z_]+)`", lines[0]))
        assert named_optional <= set(optional), (source, lines[0])
        assert names_in(lines[0].split(".")[0]) <= set(required) | set(optional), (source, lines[0])
        checked.append(source)
    assert len(checked) == 13


@pytest.mark.parametrize("source", ["mcp", "azure"])
def test_the_predicate_skill_lists_the_target_keys_of_mcp_and_azure(source):
    required, optional = server.SOURCE_FIELDS[source]
    found = re.search(r"^- The target needs (.*?)\. It may hold (.*)$", skill_text("predicate-watches").split(
        "## %s watches" % source)[1], re.M)
    assert names_in(found.group(1)) == set(required)
    assert names_in(found.group(2)) == set(optional)
