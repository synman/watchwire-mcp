"""Which watch sources this instance can serve. Every test runs the real availability.unavailable and stubs
shutil.which, subprocess.run and urllib.request.urlopen inside it; no test touches the network or gh."""

import subprocess
import types
import urllib.error
import urllib.request

import pytest

from watchwire_mcp import availability, mcpcall

pytestmark = pytest.mark.real_availability

MOUNT_SOURCES = ["aem_pipeline", "akamai_activation", "chat", "crashlytics", "jira", "mail", "presence",
                 "servicenow", "smoke_pack", "snow_approvals", "stash", "venafi_certificate"]


class FakeResponse:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("WATCHWIRE_MCP_BASE", "WATCHWIRE_PUBLIC_HOST", "WATCHWIRE_PROBE_HOSTS",
                 "WATCHWIRE_NO_AUTH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WATCHWIRE_NO_AUTH", "1")


@pytest.fixture
def no_request(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("the probe must not open a request")
    monkeypatch.setattr(availability, "_opener", fail)


def test_process_is_always_available():
    assert availability.unavailable("process") is None


@pytest.mark.parametrize("hosts", [None, "a.example.test"], ids=["unset", "set"])
def test_http_probe_needs_probe_hosts(monkeypatch, hosts):
    if hosts is not None:
        monkeypatch.setenv("WATCHWIRE_PROBE_HOSTS", hosts)
    expected = None if hosts else "WATCHWIRE_PROBE_HOSTS is unset"
    assert availability.unavailable("http_probe") == expected


def test_github_needs_gh_on_path(monkeypatch):
    monkeypatch.setattr(availability.shutil, "which", lambda name: None)
    assert availability.unavailable("github") == "gh is not on PATH"


@pytest.mark.parametrize("behaviour", ["exit-1", "oserror", "timeout"])
def test_github_without_token_is_unavailable(monkeypatch, behaviour):
    monkeypatch.setattr(availability.shutil, "which", lambda name: "/usr/bin/gh")

    def run(argv, **kwargs):
        assert argv == ["gh", "auth", "token"]
        if behaviour == "exit-1":
            return subprocess.CompletedProcess(argv, 1)
        if behaviour == "oserror":
            raise OSError("gh failed to start")
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(availability.subprocess, "run", run)
    assert availability.unavailable("github") == "gh has no token"


def test_github_with_token_is_available(monkeypatch):
    monkeypatch.setattr(availability.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(availability.subprocess, "run",
                        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0))
    assert availability.unavailable("github") is None


@pytest.mark.parametrize("source", MOUNT_SOURCES)
def test_mount_source_without_base_is_unavailable(source, no_request):
    assert availability.unavailable(source, live=True) == "no MCP base is set"


def test_jira_live_false_without_request(monkeypatch, no_request):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")
    assert availability.unavailable("jira") is None


def test_jira_live_probe_answers(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")
    seen = []

    def urlopen(req, context=None, timeout=None):
        seen.append((req.full_url, timeout))
        return FakeResponse(200)

    monkeypatch.setattr(availability, "_opener", lambda: types.SimpleNamespace(open=urlopen))
    assert availability.unavailable("jira", live=True) is None
    assert seen == [("https://mcp.example.test/atlassian-mcp", 5)]


def test_jira_live_probe_unreachable(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")

    def urlopen(req, context=None, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(availability, "_opener", lambda: types.SimpleNamespace(open=urlopen))
    assert availability.unavailable("jira", live=True) == "mount atlassian-mcp does not answer"


def test_public_host_forms_the_probe_url(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_PUBLIC_HOST", "edge.example.test")
    seen = []

    def urlopen(req, context=None, timeout=None):
        seen.append(req.full_url)
        return FakeResponse(200)

    monkeypatch.setattr(availability, "_opener", lambda: types.SimpleNamespace(open=urlopen))
    assert availability.unavailable("jira", live=True) is None
    assert seen == ["https://edge.example.test/atlassian-mcp"]


def test_chat_live_probes_the_az_teams_mount(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")
    seen = []

    def urlopen(req, context=None, timeout=None):
        seen.append((req.full_url, timeout))
        return FakeResponse(200)

    monkeypatch.setattr(availability, "_opener", lambda: types.SimpleNamespace(open=urlopen))
    assert availability.unavailable("chat", live=True) is None
    assert seen == [("https://mcp.example.test/az-teams-mcp", 5)]


def test_probe_timeout_is_five_seconds():
    assert availability.PROBE_TIMEOUT == 5


def test_probe_sends_the_bearer_header(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")
    monkeypatch.setattr(mcpcall, "_bearer", lambda: {"Authorization": "Bearer fake-probe-bearer"})
    headers = []

    def urlopen(req, context=None, timeout=None):
        headers.append(req.get_header("Authorization"))
        return FakeResponse(200)

    monkeypatch.setattr(availability, "_opener", lambda: types.SimpleNamespace(open=urlopen))
    assert availability.unavailable("jira", live=True) is None
    assert headers == ["Bearer fake-probe-bearer"]


def test_probe_302_does_not_answer(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")
    monkeypatch.setattr(availability, "_opener",
                        lambda: types.SimpleNamespace(open=lambda req, timeout=None: FakeResponse(302)))
    assert availability.unavailable("jira", live=True) == "mount atlassian-mcp does not answer"


def test_probe_302_raised_as_httperror_does_not_answer(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_MCP_BASE", "https://mcp.example.test")

    def open_(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 302, "Found", {}, None)

    monkeypatch.setattr(availability, "_opener", lambda: types.SimpleNamespace(open=open_))
    assert availability.unavailable("jira", live=True) == "mount atlassian-mcp does not answer"


def test_opener_refuses_redirects_and_uses_the_mcpcall_context():
    from watchwire_mcp.adapters.http_probe import _NoRedirect
    handlers = availability._opener().handlers
    assert sum(isinstance(h, _NoRedirect) for h in handlers) == 1
    https = [h for h in handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(https) == 1
    assert https[0]._context is mcpcall.CTX
