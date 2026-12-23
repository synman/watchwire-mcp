"""The sdk_names shim: each helper reads both SDK names and fails loudly, and no other test names an SDK attribute."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

import sdk_names

TESTS = Path(__file__).resolve().parent
RENAMED_ATTRIBUTES = {"inputSchema", "readOnlyHint", "destructiveHint", "_mcp_server"}
SDK_MODULES = ("mcp.client.streamable_http", "mcp.server.fastmcp", "mcp.server.mcpserver")


class _Bare:
    """Carries neither the 1.x nor the 2.x name."""


def _imported(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield node.module or ""


@pytest.mark.parametrize(
    "read",
    [
        lambda: sdk_names.schema(_Bare()),
        lambda: sdk_names.hint(_Bare(), "read_only"),
        lambda: sdk_names.server_version(_Bare()),
        lambda: sdk_names.transport_security(_Bare()),
    ],
    ids=["schema", "hint", "server_version", "transport_security"],
)
def test_a_helper_with_neither_name_raises(read):
    with pytest.raises(AttributeError):
        read()


def test_http_client_with_neither_name_names_both(monkeypatch):
    monkeypatch.setattr(sdk_names, "import_module", lambda name: SimpleNamespace())
    with pytest.raises(AttributeError, match="streamablehttp_client.*streamable_http_client"):
        sdk_names.http_client()


def test_an_unknown_hint_raises_value_error():
    with pytest.raises(ValueError):
        sdk_names.hint(SimpleNamespace(read_only_hint=True), "serverInfo")


def test_schema_reads_either_name():
    assert sdk_names.schema(SimpleNamespace(inputSchema={"a": 1})) == {"a": 1}
    assert sdk_names.schema(SimpleNamespace(input_schema={"a": 1})) == {"a": 1}


def test_hint_reads_either_name():
    assert sdk_names.hint(SimpleNamespace(readOnlyHint=True), "read_only") is True
    assert sdk_names.hint(SimpleNamespace(read_only_hint=False), "read_only") is False
    assert sdk_names.hint(SimpleNamespace(openWorldHint=None), "open_world") is None
    assert sdk_names.hint(SimpleNamespace(open_world_hint=True), "open_world") is True


def test_server_version_reads_either_name():
    assert sdk_names.server_version(SimpleNamespace(_mcp_server=SimpleNamespace(version="0.1.0"))) == "0.1.0"
    assert sdk_names.server_version(SimpleNamespace(version="0.1.0")) == "0.1.0"


def test_transport_security_reads_either_name():
    assert sdk_names.transport_security(SimpleNamespace(settings=SimpleNamespace(transport_security="T1"))) == "T1"
    assert sdk_names.transport_security(SimpleNamespace(transport_security="T2")) == "T2"


def test_http_client_reads_either_name(monkeypatch):
    def client(url):
        return url
    monkeypatch.setattr(sdk_names, "import_module", lambda name: SimpleNamespace(streamable_http_client=client))
    assert sdk_names.http_client() is client
    monkeypatch.setattr(sdk_names, "import_module", lambda name: SimpleNamespace(streamablehttp_client=client))
    assert sdk_names.http_client() is client


def test_tool_error_is_an_exception_class():
    assert issubclass(sdk_names.ToolError, Exception)


def test_no_other_test_file_names_an_sdk_attribute():
    checked = 0
    for path in sorted(TESTS.glob("*.py")):
        if path.name == "sdk_names.py":
            continue
        checked += 1
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in RENAMED_ATTRIBUTES, (path.name, node.attr, node.lineno)
                chained = isinstance(node.value, ast.Attribute) and node.value.attr == "settings"
                assert not (node.attr == "transport_security" and chained), (path.name, node.lineno)
        for name in _imported(tree):
            assert not any(name == m or name.startswith(m + ".") for m in SDK_MODULES), (path.name, name)
    assert checked >= 40, checked
