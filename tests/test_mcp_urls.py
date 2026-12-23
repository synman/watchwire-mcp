"""MCP servers at their own addresses, and who an agent is told to ask."""

import os

import pytest

from watchwire_mcp import availability, config, mcpcall, poller

pytestmark = pytest.mark.real_availability


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("MCP_BASE", "PUBLIC_HOST", "MCP_URLS", "MCP_BEARERS", "MCP_SERVERS", "OWNER"):
        monkeypatch.delenv("WATCHWIRE_" + name, raising=False)
    monkeypatch.setattr(config, "_mcp_bearer_files", {})
    mcpcall.forget()
    yield
    mcpcall.forget()


def test_a_named_server_uses_its_own_address_and_the_rest_use_the_base(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_URLS", "wiki-mcp=https://wiki.example.test/mcp, kb-mcp=http://127.0.0.1:9/mcp")
    assert config.mcp_url("wiki-mcp") == "https://wiki.example.test/mcp"
    assert config.mcp_url("kb-mcp") == "http://127.0.0.1:9/mcp"
    assert config.mcp_url("other") is None
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://base.example.test")
    assert config.mcp_url("wiki-mcp") == "https://wiki.example.test/mcp"
    assert config.mcp_url("other") == "https://base.example.test/other"


@pytest.mark.parametrize("value", [
    "wiki", "=https://a.example.test/mcp", "a b=https://a.example.test/mcp", "wiki=http://wiki.example.test/mcp",
    "wiki=https://user:SECRET@a.example.test/mcp", "wiki=https://a.example.test/mcp?k=SECRET", "wiki=ftp://a.example.test",
    "wiki=https://a.example.test:bad/mcp", "wiki=https://a.example.test/1,wiki=https://a.example.test/2"])
def test_an_unsafe_or_malformed_entry_is_refused_without_an_echo(monkeypatch, value):
    monkeypatch.setenv("WATCHWIRE_MCP_URLS", value)
    with pytest.raises(ValueError, match="WATCHWIRE_MCP_URLS must be name=url pairs") as refused:
        config.mcp_urls()
    assert "SECRET" not in str(refused.value)


def test_the_client_and_the_sources_use_the_named_address(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_URLS", "kb-mcp=https://kb.example.test/mcp,wiki-mcp=https://wiki.example.test/mcp")
    made = []
    monkeypatch.setattr(mcpcall, "Client", lambda url, bearer=None: made.append(url) or url)
    assert mcpcall.client_for("wiki-mcp") == "https://wiki.example.test/mcp"
    probed = []
    monkeypatch.setattr(availability, "_answers", lambda url: probed.append(url) or True)
    assert availability.unavailable("kb", live=True) is None
    assert probed == ["https://kb.example.test/mcp"]
    assert availability.unavailable("jira") == "no MCP base is set"
    monkeypatch.setenv("WATCHWIRE_MCP_SERVERS", "wiki-mcp")
    assert availability.unavailable("mcp") is None


def test_a_server_gets_its_own_bearer_and_the_rest_get_the_admin_bearer(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://base.example.test")
    monkeypatch.setenv("WATCHWIRE_MCP_BEARERS", "own-mcp=fake-own==, third=x")
    monkeypatch.setattr(mcpcall, "_bearer", lambda: {"Authorization": "Bearer fake-admin"})
    monkeypatch.setattr(mcpcall.Client, "_post", lambda self, body, expect=True: None)
    assert mcpcall.client_for("own-mcp").auth == {"Authorization": "Bearer fake-own=="}
    assert mcpcall.client_for("other").auth == {"Authorization": "Bearer fake-admin"}


@pytest.mark.parametrize("value", ["SECRET", "=SECRET", "a b=SECRET", "a=", "a=SECRET x", "a=SECRET,a=SECRET2"])
def test_a_malformed_bearer_entry_is_refused_without_an_echo(monkeypatch, value):
    monkeypatch.setenv("WATCHWIRE_MCP_BEARERS", value)
    with pytest.raises(ValueError, match="WATCHWIRE_MCP_BEARERS must be name=bearer pairs") as refused:
        config.mcp_bearers()
    assert "SECRET" not in str(refused.value)


def test_a_bearer_file_named_for_a_server_gives_that_bearer_and_never_enters_the_environment(monkeypatch, tmp_path):
    (tmp_path / "WATCHWIRE_MCP_BEARER.own-mcp").write_text("fake-own==\n", encoding="utf-8")
    monkeypatch.setenv("WATCHWIRE_MCP_BEARERS", "third=x")
    config.load_secret_files(root=str(tmp_path))
    assert config.mcp_bearers() == {"third": "x", "own-mcp": "fake-own=="}
    assert not any("fake-own" in value for value in os.environ.values())


@pytest.mark.parametrize("name,text", [("own", ""), ("own", " \n"), ("own", "SECRET x"), ("a b", "SECRET"),
                                       ("", "SECRET"), ("both", "SECRET")])
def test_a_bad_bearer_file_is_refused_without_an_echo(monkeypatch, tmp_path, name, text):
    (tmp_path / ("WATCHWIRE_MCP_BEARER." + name)).write_text(text, encoding="utf-8")
    monkeypatch.setenv("WATCHWIRE_MCP_BEARERS", "both=SECRET")
    config.load_secret_files(root=str(tmp_path))
    with pytest.raises(ValueError, match="WATCHWIRE_MCP_BEARER.<name> file one bearer") as refused:
        config.mcp_bearers()
    assert "SECRET" not in str(refused.value)


def test_an_unreadable_bearer_file_is_refused(tmp_path):
    (tmp_path / "WATCHWIRE_MCP_BEARER.own").mkdir()
    config.load_secret_files(root=str(tmp_path))
    with pytest.raises(ValueError):
        config.mcp_bearers()


def test_an_address_alone_does_not_let_a_watch_call_the_server(monkeypatch):
    from watchwire_mcp.adapters import mcp
    monkeypatch.setenv("WATCHWIRE_MCP_URLS", "wiki-mcp=https://wiki.example.test/mcp")
    with pytest.raises(ValueError, match="mcp server wiki-mcp is not wired to watchwire yet"):
        mcp.validate({"server": "wiki-mcp", "tool": "t", "predicate": {"kind": "changes"}})


def test_named_addresses_bypass_a_proxy(monkeypatch):
    monkeypatch.setattr(mcpcall, "_bearer", mcpcall._bearer)
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("WATCHWIRE_MCP_URLS", "a=https://h.example.test/a,b=https://h.example.test/b")
    poller.start_runtime(lambda: "tok")
    assert os.environ["NO_PROXY"] == "localhost,h.example.test"


def test_the_owner_to_ask_can_be_named(monkeypatch):
    assert config.owner_contact() == "this service's owner"
    monkeypatch.setenv("WATCHWIRE_OWNER", "ops@host-a")
    assert "tell ops@host-a with the server name" in availability.server_invitation("x-mcp", ["a-mcp"])
    assert "tell ops@host-a that you want jira" in availability.invitation("jira", "no MCP base is set")


def test_every_gap_names_the_setup_that_closes_it():
    from watchwire_mcp.store import SOURCES
    texts = {source: availability.needs(source) for source in SOURCES if source != "process"}
    assert "WATCHWIRE_PROBE_HOSTS" in texts["http_probe"] and "GH_TOKEN" in texts["github"]
    assert "WATCHWIRE_MCP_SERVERS" in texts["mcp"] and "WATCHWIRE_AZ_BIN" in texts["azure"]
    assert texts["kb"].startswith("a running kb-mcp server, named in WATCHWIRE_MCP_URLS")
    assert texts["chat"].startswith("a running az-teams-mcp server")
