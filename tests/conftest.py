"""Shared test setup: a taken secret cache never leaks from one test into the next."""

import contextlib
import os

import pytest

# The site this suite pretends to serve. Set before the import, because config reads these at import.
os.environ.update(WATCHWIRE_HOSTS="node-a,node-b", WATCHWIRE_SENDER="watchwire-relay@node-b",
                  WATCHWIRE_OWNER="ops@node-a")

from watchwire_mcp import availability, checks, config, reading


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_availability: keep the real availability.unavailable instead of the all-sources stub")
    config.addinivalue_line("markers", "real_reading: keep the real reading.look instead of the stub")
    config.addinivalue_line("markers", "real_regex_limit: keep the service's own regex time limit")


@contextlib.contextmanager
def kept_proxy_env():
    """The pusher and the service add hosts to these two variables in os.environ itself. monkeypatch records
    nothing for a variable it found unset, so the value is put back here."""
    before = {key: os.environ.get(key) for key in ("NO_PROXY", "no_proxy")}
    try:
        yield
    finally:
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture(autouse=True)
def proxy_env_does_not_leak():
    with kept_proxy_env():
        yield


@pytest.fixture(autouse=True)
def reset_taken_secrets(monkeypatch):
    monkeypatch.setattr(config, "_secrets", None)


@pytest.fixture(autouse=True)
def patient_regex_child(request, monkeypatch):
    """A busy test host can take seconds to start the regex child. That is not a slow regex, so tests
    wait longer than the service does. A test of the limit itself passes its own timeout, or is
    marked real_regex_limit."""
    if not request.node.get_closest_marker("real_regex_limit"):
        monkeypatch.setattr(checks, "REGEX_TIMEOUT", 30.0)


@pytest.fixture(autouse=True)
def stub_availability(request, monkeypatch):
    if request.node.get_closest_marker("real_availability"):
        return
    monkeypatch.setattr(availability, "unavailable", lambda source, live=False: None)


@pytest.fixture(autouse=True)
def stub_reading(request, monkeypatch):
    """watch_add shows a live reading. No test may reach a source for it unless it asks to."""
    if not request.node.get_closest_marker("real_reading"):
        monkeypatch.setattr(reading, "look", lambda source, target: {"read_at": 1, "value": "stub", "notes": []})


@pytest.fixture
def short_regex_bound(monkeypatch):
    """Cut checks.bounded_search's default timeout to 0.5 s and return it.

    The slow-pattern tests only need the search to be killed at the bound,
    so a short bound proves the same thing as the 2 s production bound.
    """
    from watchwire_mcp import checks
    monkeypatch.setattr(checks.bounded_search, "__defaults__", (0.5,))
    return 0.5
