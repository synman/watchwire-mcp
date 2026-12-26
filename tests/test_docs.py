"""Evergreen checks that the documents in docs/ and README.md still match the code. No network."""

import json
import os
import re

import pytest

from watchwire_mcp import server
from watchwire_mcp.checks import KINDS, validate_checks
from watchwire_mcp.store import Store

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(APP_DIR, "docs", "templates", "watch-add-process.json")
OWNER = "watcher@node-a"

# Error and log texts that docs/troubleshooting.md quotes. Each must appear in the document and in
# some .py file under watchwire_mcp/ or pusher/.
TROUBLESHOOTING_ERRORS = [
    "this tool requires the mcp-admin-token bearer header",
    "admin token unavailable",
    "node must be ",
    "is already defined differently",
    "path must start with ~/ and have no .. segment",
    "unknown check kind",
    "target missing",
    "target has unknown key(s)",
    "report stale: no report within",
    "push failed: ",
    "bad check list from service",
    "check items with no usable name",
    "config error: ",
    "owner host not served",
    "check names across its watches",
    "regex does not compile",
    "regex is too complex",
    "probe pattern is too complex",
    "probe when value is too complex",
    "is not available on this instance",
    "instructions must not be empty; omit them for a watch without any",
    "instructions must not hold control characters",
]

# Wake line formats that docs/operators-guide.md quotes from watchwire_mcp/adapters/process.py.
WAKE_FORMATS = [
    "Process %s down on %s",
    "Process %s up again on %s",
    "Check %s could not be read on %s, it may be up or down",
    "Check %s reads true again on %s",
    "Node %s report stale: no report within %s s, pusher or node is down",
    "Node %s reporting again",
    "Check %s matched on %s",
    "Check %s changed on %s",
]


# Wake line formats that docs/operators-guide.md quotes from watchwire_mcp/adapters/http_probe.py.
HTTP_PROBE_FORMATS = [
    "%s unreachable",
    "%s reachable again",
    "%s now %s (value %s)",
    "%s no longer %s",
]


# Wake line formats that docs/operators-guide.md quotes from watchwire_mcp/adapters/azure.py.
AZURE_FORMATS = [
    "Azure check %s: now %s, value %s",
    "Azure check %s: no longer %s, value %s",
    "Azure check %s: changed, value %s",
    "Azure check %s failing: %s",
    "Azure check %s reading again",
]

# Refusal texts that docs/troubleshooting.md quotes from watchwire_mcp/adapters/azure.py.
AZURE_ERRORS = [
    "azure command must be read-only (list, show, get, graph query or rest --method get)",
    "azure command may not read a credential",
    "azure command may not carry a credential",
    "azure expr uses something that is not allowed",
    "azure command group not allowed",
    "azure command flag not allowed",
    "azure interval must be an integer",
    "az is not installed",
]


def read(*parts):
    with open(os.path.join(APP_DIR, *parts), encoding="utf-8") as fh:
        return fh.read()


def code_text():
    chunks = []
    for root in ("watchwire_mcp", "pusher"):
        for dirpath, _, names in os.walk(os.path.join(APP_DIR, root)):
            for name in names:
                if name.endswith(".py"):
                    with open(os.path.join(dirpath, name), encoding="utf-8") as fh:
                        chunks.append(fh.read())
    return "\n".join(chunks)


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "w.db"))


@pytest.fixture
def mcp(store):
    return server.build_server(store)


@pytest.mark.parametrize("doc", ["docs/glossary.md", "docs/operators-guide.md"])
def test_every_check_kind_is_named(doc):
    text = read(*doc.split("/"))
    for kind in KINDS:
        assert "`%s`" % kind in text, (doc, kind)


def test_troubleshooting_quotes_real_error_texts():
    troubleshooting = read("docs", "troubleshooting.md")
    source = code_text()
    for text in TROUBLESHOOTING_ERRORS:
        assert text in troubleshooting, text
        assert text in source, text


def test_wake_formats_match_process_adapter():
    guide = read("docs", "operators-guide.md")
    adapter = read("watchwire_mcp", "adapters", "process.py")
    for fmt in WAKE_FORMATS:
        assert fmt in guide, fmt
        assert fmt in adapter, fmt


def test_http_probe_formats_match_adapter():
    guide = read("docs", "operators-guide.md")
    adapter = read("watchwire_mcp", "adapters", "http_probe.py")
    for fmt in HTTP_PROBE_FORMATS:
        assert fmt in guide, fmt
        assert fmt in adapter, fmt


def test_azure_formats_and_errors_match_adapter():
    guide = read("docs", "operators-guide.md")
    adapter = read("watchwire_mcp", "adapters", "azure.py")
    for fmt in AZURE_FORMATS:
        assert fmt in guide, fmt
        assert fmt in adapter, fmt
    troubleshooting = read("docs", "troubleshooting.md")
    for text in AZURE_ERRORS:
        assert text in troubleshooting, text
        assert text in adapter, text
    assert "azure rest url must be https://management.azure.com" in troubleshooting
    assert 'REST_HOST = "management.azure.com"' in adapter
    for word in ("SECRET_WORDS", "REFUSED_GROUPS", "REFUSED_FLAGS", "CREDENTIAL_FLAGS"):
        for item in getattr(__import__("watchwire_mcp.adapters.azure", fromlist=[word]), word):
            assert "`%s`" % item in guide, item


MCP_FORMATS = [
    "MCP call %s: now %s, value %s",
    "MCP call %s: no longer %s, value %s",
    "MCP call %s: changed, value %s",
    "MCP call %s failing: %s",
    "MCP call %s reading again",
]

MCP_ERRORS = [
    "is not wired to watchwire yet",
    "mcp server must be a server name, not an address",
    "is not marked readOnlyHint true on",
    "is not listed on",
    "did not list its tools",
    "mcp arguments may not carry a credential",
    "mcp select must be keys and [*] or [n], joined by dots",
    "mcp value is not a number; narrow it with select",
]


def test_mcp_formats_and_errors_match_adapter():
    guide = read("docs", "operators-guide.md")
    adapter = (read("watchwire_mcp", "adapters", "mcp.py") + read("watchwire_mcp", "select.py")
               + read("watchwire_mcp", "server.py") + read("watchwire_mcp", "availability.py"))
    troubleshooting = read("docs", "troubleshooting.md")
    for fmt in MCP_FORMATS:
        assert fmt in guide, fmt
        assert fmt in adapter, fmt
    for text in MCP_ERRORS:
        assert text in troubleshooting, text
        assert text in adapter, text
    for word in ("token", "password", "api_key"):
        assert "`%s`" % word in guide and '"%s"' % word in adapter, word


def test_mail_formats_and_errors_match_adapter():
    guide, adapter = read("docs", "operators-guide.md"), read("watchwire_mcp", "adapters", "mail.py")
    for fmt in ("Mail from %s at %s: %s",
                "Mail search full: over %d messages since the last read, older ones may be missed"):
        assert fmt in guide and fmt in adapter, fmt
    troubleshooting = read("docs", "troubleshooting.md")
    assert "mail query must be 1 to 200 printable characters on one line" in troubleshooting
    assert "mail query may not hold a double quote" in troubleshooting


EXPIRY_PINS = {
    "docs/glossary.md": "Omitted means no expiry",
    "docs/operators-guide.md": "No expiry by default",
    "docs/sop-monitor-a-process.md": "never ends by itself",
    "docs/troubleshooting.md": "was added with `days`",
}


@pytest.mark.parametrize("doc", sorted(EXPIRY_PINS))
def test_expiry_wording_is_pinned(doc):
    assert EXPIRY_PINS[doc] in read(*doc.split("/")), doc


def test_no_document_states_a_seven_day_default():
    for doc in ["README.md"] + ["docs/" + n for n in sorted(os.listdir(os.path.join(APP_DIR, "docs")))
                                if n.endswith(".md")]:
        assert not re.search(r"(?i)default 7|7 days|seven days", read(*doc.split("/"))), doc


def test_source_counts_match_sources():
    from watchwire_mcp.store import SOURCES
    count = str(len(SOURCES))
    assert "There are %s, listed by `watch_sources`" % count in read("docs", "glossary.md")
    reference = read("docs", "reference.md")
    assert "The %s watch sources" % count in reference
    assert "%d modules, %s sources" % (len(SOURCES) - 1, count) in reference
    assert "**%s sources.**" % count in read("README.md")
    for source in SOURCES:
        assert "\n- `%s`: " % source in reference, source
    assert "across %s sources" % count in read("watchwire_mcp", "server.py")
    assert "List the %s watch sources" % count in read("watchwire_mcp", "server.py")


DOCS = ["README.md"] + ["docs/" + n for n in sorted(os.listdir(os.path.join(APP_DIR, "docs"))) if n.endswith(".md")]


def anchors(text):
    """The heading anchors GitHub makes for a document."""
    heads = re.findall(r"(?m)^#+ (.+)$", re.sub(r"(?ms)^ *```.*?^ *```", "", text))
    return {re.sub(r"[^\w\- ]", "", head.lower()).replace(" ", "-") for head in heads}


@pytest.mark.parametrize("doc", DOCS)
def test_every_link_leads_somewhere(doc):
    base = os.path.dirname(os.path.join(APP_DIR, doc))
    for link in re.findall(r"\]\(([^)\s]+)\)", read(*doc.split("/"))):
        if link.startswith("http"):
            continue
        path, _, anchor = link.partition("#")
        target = os.path.normpath(os.path.join(base, path)) if path else os.path.join(APP_DIR, doc)
        assert os.path.exists(target), (doc, link)
        if anchor:
            with open(target, encoding="utf-8") as fh:
                assert anchor in anchors(fh.read()), (doc, link)


def test_template_is_valid_json_and_previews(mcp, store):
    with open(TEMPLATE, encoding="utf-8") as fh:
        args = json.load(fh)
    assert args["confirmed"] is False
    assert "days" not in args
    validate_checks(args["target"]["checks"])
    kinds = {check["kind"] for check in args["target"]["checks"]}
    assert kinds == set(KINDS)
    args["watch_id"] = "docs-test"
    args["owner"] = OWNER
    preview = mcp._tool_manager.get_tool("watch_add").fn.__wrapped__(**args)
    assert preview["confirmation_required"] is True
    assert store.list(OWNER, "all") == []


START_REFUSALS = [
    "relay bearer unavailable, refusing to start",
    "relay bearer too short, refusing to start",
    "relay bearer equals the admin token, refusing to start",
    "agent url invalid, refusing to start",
    "timer floor invalid, refusing to start",
]


def test_host_agent_start_refusals_quoted_in_guide_and_code():
    guide = read("docs", "operators-guide.md")
    source = read("watchwire_mcp", "server.py")
    for text in START_REFUSALS:
        assert text in guide, text
        assert text in source, text


def test_the_settings_table_names_the_host_agent_settings():
    reference = read("docs", "reference.md")
    assert "| `WATCHWIRE_AGENT_URL` |" in reference
    assert "| `WATCHWIRE_RELAY_BEARER` |" in reference


def test_the_guide_shows_the_instructions_block_as_a_wake_writes_it():
    from watchwire_mcp import wake
    guide = read("docs", "operators-guide.md")
    block = guide.split("## Watch instructions")[1].split("```\n")[1]
    lines = block.splitlines()
    told = "\n".join(line[2:] for line in lines if line.startswith("| "))
    assert wake.wake_body([lines[-1]], {"review-chat": told}) == block.rstrip("\n")


@pytest.mark.parametrize("doc", ["docs/reference.md", "docs/operators-guide.md", "docs/glossary.md", "docs/troubleshooting.md"])
def test_the_instructions_cap_is_the_code_s(doc):
    assert "at most %d" % server.INSTRUCTIONS_MAX in read(*doc.split("/")) or (
        "1 to %d characters" % server.INSTRUCTIONS_MAX in read(*doc.split("/"))), doc


def test_the_chat_section_matches_the_code():
    from watchwire_mcp import digest, watch
    guide, trouble = read("docs", "operators-guide.md"), read("docs", "troubleshooting.md")
    assert digest.CUT % 212 in guide
    assert "up to %d plain strings of at most %d characters" % (
        watch.SKIP_OPENINGS_MAX, watch.SKIP_OPENING_CHARS_MAX) in guide
    with pytest.raises(ValueError) as refused:
        watch.check_target({"id": "c", "skip_openings": [""]})
    assert str(refused.value) in trouble


def test_the_guide_names_every_source_that_polls_slower_than_a_minute():
    import importlib
    from watchwire_mcp.store import SOURCES
    step = read("docs", "operators-guide.md").split("2. Wait until the old watch has polled once more.")[1].split("\n")[0]
    for source in SOURCES:
        if source == "chat":
            continue
        gap = importlib.import_module("watchwire_mcp.adapters." + source).MIN_POLL
        assert (("`%s`" % source) in step) is (gap > 60 or source in ("azure", "mcp")), (source, gap)


def test_the_readme_lists_every_declared_dependency():
    project = read("pyproject.toml")
    section = read("README.md").split("\n## Dependencies\n")[1].split("\n## ")[0]
    lists = re.findall(r"^(?:dependencies|test) = \[(.*)\]$", project, re.M)
    names = [re.match(r"[\w-]+", item).group() for found in lists for item in re.findall(r'"([^"]+)"', found)]
    assert len(lists) == 2 and "mcp" in names and "pytest" in names
    assert [name for name in names if name not in re.findall(r"`([\w-]+)", section)] == []


def probe_script(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, os.path.join(APP_DIR, "pusher", "probes", name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("script", ["host_probes", "account_probes"])
def test_the_reference_names_every_subcommand_of_a_probe_script(script):
    """The sentence that names a script lists its subcommands, each one and no other."""
    found = re.search(r"`pusher/probes/%s\.py`[^.]*?with the subcommands ([^.]*?)(?:\.|$)" % script,
                      read("docs", "reference.md"), re.M)
    assert found, script
    assert sorted(re.findall(r"`([a-z-]+)`", found.group(1))) == sorted(probe_script(script).ARG_COUNTS)


def test_the_reference_names_the_sources_whose_target_text_names_a_skill(mcp):
    import asyncio
    import sdk_names
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    text = sdk_names.schema(tools["watch_add"])["properties"]["target"]["description"]
    # One piece per source: from its "A <source> target is" to the next one.
    pieces = re.split(r"(?=\bAn? [a-z_]+ target is \{)", text)[1:]
    named = {re.match(r"An? ([a-z_]+) target", piece).group(1) for piece in pieces
             if re.search(r"; see the [a-z-]+ skill", piece)}
    assert len(pieces) > len(named) > 0
    found = re.search(r"names the one for (\w+) sources: ([^.]*)\.", read("docs", "reference.md"))
    listed = set(re.findall(r"`([a-z_]+)`", found.group(2)))
    assert listed == named
    assert found.group(1) == {4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}[len(named)]


def test_the_unread_numbers_in_the_documents_are_the_code_values():
    import sys
    sys.path.insert(0, os.path.join(APP_DIR, "pusher"))
    import watch_push
    count = watch_push.UNREAD_CHECKS
    assert watch_push.PROBE_UNREAD == 2 and watch_push.RUN_TIMEOUT == 10
    assert "before it is reported false (default %d)" % count in read("docs", "reference.md")
    assert "| %d in a row | Unread cycles before a check reads false (`unread_checks`)" % count in read(
        "docs", "operators-guide.md")
    assert "`unread_checks` unread cycles in a row, %d by default" % count in read("docs", "operators-guide.md")
    assert "- `unread_checks`: optional, default %d." % count in read("docs", "install-guide.md")
    assert "Default %d, set in the pusher config" % count in read("docs", "glossary.md")
    for skill in ("watching", "claude-accounts"):
        assert "only after %d unread cycles in a row" % count in read("watchwire_mcp", "skills", skill, "SKILL.md")
    assert "reads down only after %d unread cycles in a row" % count in read("docs", "architecture.md")
    assert "Exit %d means the probe could not read its state" % watch_push.PROBE_UNREAD in read("docs", "reference.md")
    assert "a check stayed unread <n> cycles in a row; reported false" in read("docs", "operators-guide.md")
    assert "a check stayed unread %d cycles in a row; reported false" in read("pusher", "watch_push.py")


def test_the_held_exit_code_in_the_documents_is_the_one_the_pusher_and_the_probe_use():
    import sys
    sys.path.insert(0, os.path.join(APP_DIR, "pusher"))
    import watch_push
    held = watch_push.PROBE_HELD
    assert "HEALTHY, UNHEALTHY, FAILED, NOT_JUDGED = 0, 1, 2, %d\n" % held in read(
        "pusher", "probes", "account_probes.py")
    assert "2 usage error or failed read, %d not judged (only with --failed-read-ok)" % held in read(
        "pusher", "probes", "account_probes.py")
    reference = read("docs", "reference.md")
    assert "Exit %d means the probe chose not to judge" % held in reference
    assert "exit %d is held at its last value with no limit, and any other exit is false" % held in reference
    assert "A probe that exits %d is held the same way and is not counted here" % held in reference
    guide = read("docs", "operators-guide.md")
    assert "Exit %d comes only with `--failed-read-ok`, and means not judged." % held in guide
    assert "The probe then exits %d, and the pusher keeps the check at its last verdict" % held in guide
    assert "Exit %d is held with no limit and never counts toward that number." % held in guide
    assert "A probe that exits %d asks for the same hold with no limit" % held in guide
    assert "exit %d holds its last value with no limit" % held in read("docs", "glossary.md")
    assert "A probe that exits %d is not this case" % held in read("docs", "troubleshooting.md")
    accounts = read("watchwire_mcp", "skills", "claude-accounts", "SKILL.md")
    assert "The probe then exits %d, the reason line ends \"not judged\"" % held in accounts
    assert "Exit %d is not judged." % held in accounts
    assert "Exit %d is held with no limit" % held in accounts
    assert "Exit %d means not judged: the last value is held with no limit." % held in read(
        "watchwire_mcp", "skills", "watching", "SKILL.md")


def test_the_dry_run_words_in_the_documents_are_the_ones_the_pusher_prints():
    source = read("pusher", "watch_push.py")
    assert '"unread" if ok is None else "held" if ok is HELD else' in source
    assert '"true" if ok else "false"))' in source
    for doc in ("docs/reference.md", "docs/install-guide.md"):
        text = read(*doc.split("/"))
        assert "`name true`, `name false`, `name unread` or `name held`" in text, doc
        assert "`name true` or `name false`" not in text, doc
        assert "`name false` or `name unread`" not in text, doc
