"""The pusher bearer: the env admin token first, then the vault. Fake values only, no vault is read."""

import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from watchwire_mcp import config, mcpcall

FAKE_ENV_TOKEN = "fake-admin-token-0123456789abcdef"
FAKE_VAULT_TOKEN = "fake-vault-token-fedcba9876543210"


def drop_vault_modules():
    for name in [m for m in sys.modules if m == "vault_secrets" or m.startswith("vault_secrets.")]:
        del sys.modules[name]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    monkeypatch.delenv("WATCHWIRE_NO_AUTH", raising=False)
    monkeypatch.delenv("WATCHWIRE_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("WATCHWIRE_ISAAC_ROOT", str(tmp_path / "empty-root"))
    config._secrets = None
    drop_vault_modules()
    saved_path = list(sys.path)
    yield
    config._secrets = None
    sys.path[:] = saved_path
    drop_vault_modules()


def fake_vault_root(tmp_path, value):
    """Lay out <root>/security/node-vault-mcp/services/vault_secrets with a fake core and settings."""
    services = tmp_path / "vault-root" / "security" / "node-vault-mcp" / "services"
    pkg = services / "vault_secrets"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "core.py").write_text(
        "def get_secret_value(name):\n    return %r\n" % value)
    (pkg / "settings.py").write_text("def get(key, default=None):\n    return default\n")
    return str(tmp_path / "vault-root")


def test_env_token_is_the_bearer_and_the_vault_is_never_touched(monkeypatch, tmp_path):
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", FAKE_ENV_TOKEN)
    assert mcpcall._bearer() == {"Authorization": "Bearer " + FAKE_ENV_TOKEN}
    assert "vault_secrets" not in sys.modules


def test_env_token_is_stripped(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", "  " + FAKE_ENV_TOKEN + "  ")
    assert mcpcall._bearer() == {"Authorization": "Bearer " + FAKE_ENV_TOKEN}


@pytest.mark.parametrize("env_value", ["   ", None], ids=["blank", "unset"])
def test_blank_or_unset_env_falls_through_to_the_vault(monkeypatch, tmp_path, env_value):
    if env_value is not None:
        monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", env_value)
    monkeypatch.setenv("WATCHWIRE_ISAAC_ROOT", fake_vault_root(tmp_path, FAKE_VAULT_TOKEN))
    assert mcpcall._bearer() == {"Authorization": "Bearer " + FAKE_VAULT_TOKEN}


def test_no_auth_wins_over_the_env_token(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_NO_AUTH", "1")
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", FAKE_ENV_TOKEN)
    assert mcpcall._bearer() == {}


def test_taken_secret_is_used_and_removed_from_the_environment(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", FAKE_ENV_TOKEN)
    config.take_secrets()
    assert "WATCHWIRE_ADMIN_TOKEN" not in os.environ
    assert mcpcall._bearer() == {"Authorization": "Bearer " + FAKE_ENV_TOKEN}


def _start(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return srv


def _stop(srv):
    srv.shutdown()
    srv.server_close()


def _redirector(target_port):
    class _Redirect(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:%d/x" % target_port)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    return _Redirect


def _recorder(hits):
    class _Record(BaseHTTPRequestHandler):
        def _record(self):
            hits.append((self.command, "Authorization" in self.headers))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _record

        def log_message(self, *args):
            pass

    return _Record


def test_opener_refuses_redirect_and_the_bearer_never_reaches_the_target():
    hits = []
    target = _start(_recorder(hits))
    src = _start(_redirector(target.server_address[1]))
    try:
        req = urllib.request.Request("http://127.0.0.1:%d/mcp" % src.server_address[1], data=b"{}",
                                     headers={"Authorization": "Bearer FAKE-TEST-TOKEN"}, method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            mcpcall._OPENER.open(req, timeout=5)
        assert exc.value.code == 302
        assert hits == []
    finally:
        _stop(src)
        _stop(target)


class _FakeOpener:
    def __init__(self):
        self.reqs = []

    def open(self, req, timeout=None):
        self.reqs.append(req)
        raise urllib.error.HTTPError(req.full_url, 302, "Found", {}, None)


def test_client_post_goes_through_the_module_opener(monkeypatch):
    fake = _FakeOpener()
    monkeypatch.setattr(mcpcall, "_OPENER", fake)
    c = mcpcall.Client.__new__(mcpcall.Client)
    c.url, c.sid, c.auth, c.n = "http://127.0.0.1:9/mcp", None, {}, 0
    with pytest.raises(urllib.error.HTTPError):
        c._post({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert len(fake.reqs) == 1
