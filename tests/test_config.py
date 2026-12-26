"""The public host is configuration: WATCHWIRE_PUBLIC_HOST feeds the allowed Host headers when no explicit list is set."""

import ast
import builtins
import importlib
import logging
import os
import re
import subprocess

import pytest

from watchwire_mcp import config, server


def test_public_host_unset_is_none(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_PUBLIC_HOST", raising=False)
    assert config.public_host() is None


def test_public_host_empty_or_blank_is_none(monkeypatch):
    for value in ("", "   "):
        monkeypatch.setenv("WATCHWIRE_PUBLIC_HOST", value)
        assert config.public_host() is None


def test_public_host_is_stripped(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_PUBLIC_HOST", " watch.example.test ")
    assert config.public_host() == "watch.example.test"


def test_allowed_hosts_default_starts_with_public_host(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("WATCHWIRE_PUBLIC_HOST", "watch.example.test")
    monkeypatch.setenv("WATCHWIRE_PORT", "8791")
    assert config.allowed_hosts() == ["watch.example.test", "127.0.0.1:8791", "localhost:8791"]


def test_allowed_hosts_default_without_public_host_is_loopback_only(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("WATCHWIRE_PUBLIC_HOST", raising=False)
    monkeypatch.setenv("WATCHWIRE_PORT", "8791")
    assert config.allowed_hosts() == ["127.0.0.1:8791", "localhost:8791"]


def test_allowed_hosts_explicit_list_ignores_public_host(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_PUBLIC_HOST", "watch.example.test")
    monkeypatch.setenv("WATCHWIRE_ALLOWED_HOSTS", "other.example.test, 127.0.0.1:1")
    assert config.allowed_hosts() == ["other.example.test", "127.0.0.1:1"]


# Configurable hosts, sender, isaac root, bind address and whisper/db paths.
# Import-time values are re-read by reloading config after the env changes; the fixture restores
# the default env and puts the saved namespace back so no other test sees the change.

WATCHWIRE_ENV = ("WATCHWIRE_HOSTS", "WATCHWIRE_SENDER", "WATCHWIRE_ISAAC_ROOT",
                 "WATCHWIRE_WHISPER_SERVICES", "WATCHWIRE_DB", "WATCHWIRE_BIND",
                 "WATCHWIRE_ADMIN_TOKEN")


@pytest.fixture
def reload_config(monkeypatch):
    def reload_with(**env):
        for name in WATCHWIRE_ENV:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return importlib.reload(config)

    # A reload makes new function objects, while other modules keep the old ones by name. Putting the
    # original namespace back afterwards leaves every later test with the one set of objects.
    before = dict(vars(config))
    yield reload_with
    monkeypatch.undo()
    vars(config).clear()
    vars(config).update(before)


def test_hosts_env_row(reload_config):
    cfg = reload_config(WATCHWIRE_HOSTS="laptop-1, watch-1")
    assert cfg.HOSTS == ("laptop-1", "watch-1")
    assert cfg.hosts_text() == "laptop-1 or watch-1"
    assert cfg.owner_host_ok("a@laptop-1")
    assert not cfg.owner_host_ok("a@node-a")


def test_hosts_env_no_host_raises(reload_config):
    with pytest.raises(ValueError, match="^WATCHWIRE_HOSTS names no host$"):
        reload_config(WATCHWIRE_HOSTS=" , ")


def test_hosts_three_names_text(monkeypatch):
    monkeypatch.setattr(config, "HOSTS", ("a", "b", "c"))
    assert config.hosts_text() == "a, b or c"


def test_an_unset_site_imports_and_names_no_host(reload_config):
    cfg = reload_config()
    assert (cfg.HOSTS, cfg.SENDER, cfg.hosts_text()) == ((), "", "")
    assert not cfg.owner_host_ok("a@node-a")
    assert cfg.missing_settings() == ["WATCHWIRE_HOSTS", "WATCHWIRE_SENDER"]
    assert reload_config(WATCHWIRE_HOSTS="a", WATCHWIRE_SENDER=" ").missing_settings() == ["WATCHWIRE_SENDER"]
    assert reload_config(WATCHWIRE_HOSTS="a", WATCHWIRE_SENDER="r@a").missing_settings() == []


def test_the_code_names_no_site():
    """A node name in the code is a hidden default: every site value comes from a setting."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    paths = [os.path.join(folder, name) for top in ("watchwire_mcp", "pusher")
             for folder, _dirs, names in os.walk(os.path.join(root, top)) for name in names if name.endswith(".py")]
    assert len(paths) > 20
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        for word in ("laptop-1", "agents-1", "watch-1", "nas-1", "example.com"):
            assert word not in text, (path, word)


def test_no_tracked_file_holds_a_private_name():
    """The names to keep out would leak if listed here, so they live in a file outside the repository:
    one case-insensitive regular expression per line."""
    words = os.path.expanduser(os.environ.get("WATCHWIRE_PRIVATE_NAMES") or "~/.config/watchwire-mcp/private-names")
    if not os.path.isfile(words):
        pytest.skip("no private names file on this machine")
    with open(words, encoding="utf-8") as fh:
        banned = [re.compile(line.strip(), re.I) for line in fh if line.strip() and not line.startswith("#")]
    assert banned
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.exists(os.path.join(root, ".git")):
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True).stdout.split("\0")
    else:      # a shipped copy has no index: every file in it is checked, bar caches and hidden directories
        listed = [os.path.relpath(os.path.join(here, name), root) for here, dirs, names in os.walk(root) for name in names
                  if not any(part.startswith(".") or part == "__pycache__" for part in os.path.relpath(here, root).split(os.sep) if part != ".")]
    paths = [name for name in listed if name and os.path.isfile(os.path.join(root, name))]
    assert len(paths) > 60
    for name in paths:
        with open(os.path.join(root, name), encoding="utf-8", errors="replace") as fh:
            text = name + "\n" + fh.read()
        for number, pattern in enumerate(banned, 1):
            assert not pattern.search(text), "%s matches line %d of the private names file" % (name, number)


def plain_environments(source):
    """The lines that copy the whole environment into a plain dict. log_checks.Env is the type that prints no value."""
    def whole(node):
        return ast.unparse(node) in ("os.environ", "os.environ.items()")

    tree, kept = ast.parse(source), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == "Env":
            kept.update(id(argument) for argument in node.args)
    return sorted(node.lineno for node in ast.walk(tree) if id(node) not in kept and (
        isinstance(node, ast.Call) and (ast.unparse(node.func) == "os.environ.copy" or (
            ast.unparse(node.func) == "dict" and any(map(whole, node.args + [word.value for word in node.keywords]))))
        or isinstance(node, ast.Dict) and any(key is None and whole(value) for key, value in zip(node.keys, node.values))
        or isinstance(node, ast.DictComp) and any(whole(part.iter) for part in node.generators)))


def test_no_test_holds_the_environment_in_a_plain_dict():
    """pytest prints the arguments of a failed call, so a plain copy of the environment would print its keys' values."""
    folder = os.path.dirname(os.path.abspath(__file__))
    names = [name for name in sorted(os.listdir(folder)) if name.endswith(".py") and name != "log_checks.py"]  # the kit's own
    assert "test_wake.py" in names and len(names) > 40
    for name in names:
        with open(os.path.join(folder, name), encoding="utf-8") as fh:
            assert plain_environments(fh.read()) == [], name


@pytest.mark.parametrize("line", [
    "a = dict(os.environ)", "a = dict(os.environ, B='1')", "a = dict(**os.environ)", "a = dict(os.environ.items())",
    "a = os.environ.copy()", "a = {**os.environ, 'B': '1'}", "a = {k: v for k, v in os.environ.items() if k}"])
def test_each_way_to_copy_the_environment_is_seen(line):
    assert plain_environments(line) == [1]
    assert plain_environments("a = log_checks.Env(os.environ, B='1')\nb = Env({**os.environ})\nmock.patch.dict(os.environ)") == []


def test_sender_env_row(reload_config):
    cfg = reload_config(WATCHWIRE_SENDER="watchwire-relay@watch-1")
    assert cfg.SENDER == "watchwire-relay@watch-1"


def test_isaac_root_env_row(reload_config):
    cfg = reload_config(WATCHWIRE_ISAAC_ROOT="~/ai/isaac")
    home = os.path.expanduser("~")
    assert cfg.isaac_root() == home + "/ai/isaac"
    assert cfg.whisper_services_dir() == home + "/ai/isaac/routing/node-whisper-mcp/services"


def test_whisper_services_env_wins_and_expands(reload_config):
    cfg = reload_config(WATCHWIRE_WHISPER_SERVICES="~/w", WATCHWIRE_ISAAC_ROOT="~/ai/isaac")
    assert cfg.whisper_services_dir() == os.path.expanduser("~") + "/w"


def test_db_path_env_expands(reload_config):
    cfg = reload_config(WATCHWIRE_DB="~/x.db")
    assert cfg.db_path() == os.path.expanduser("~") + "/x.db"


def test_bind_env_row_and_default(reload_config):
    assert reload_config(WATCHWIRE_BIND="0.0.0.0").bind() == "0.0.0.0"
    assert reload_config().bind() == "127.0.0.1"


# agent_url and relay_bearer

AGENT_REFUSAL = "WATCHWIRE_AGENT_URL must be https, or http to a loopback host, with no path"


def test_agent_url_unset_or_blank_is_none(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_AGENT_URL", raising=False)
    assert config.agent_url() is None
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", "   ")
    assert config.agent_url() is None


def test_agent_url_loopback_http_is_kept(monkeypatch):
    for value in ("http://127.0.0.1:24999", "http://localhost:24999", "http://[::1]:24999",
                  "http://127.8.9.10:24999"):
        monkeypatch.setenv("WATCHWIRE_AGENT_URL", value)
        assert config.agent_url() == value


def test_agent_url_refuses_plain_http_to_a_public_address(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", "http://10.0.0.5:24999")
    with pytest.raises(ValueError) as info:
        config.agent_url()
    assert str(info.value) == AGENT_REFUSAL
    assert "10.0.0.5" not in str(info.value)


def test_agent_url_refuses_plain_http_to_a_public_name(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", "http://agent.example.test")
    with pytest.raises(ValueError) as info:
        config.agent_url()
    assert str(info.value) == AGENT_REFUSAL
    assert "agent.example.test" not in str(info.value)


def test_agent_url_refuses_a_path(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", "https://agent.example.test/api")
    with pytest.raises(ValueError) as info:
        config.agent_url()
    assert str(info.value) == AGENT_REFUSAL
    assert "agent.example.test" not in str(info.value)


def test_agent_url_https_strips_trailing_slash(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", " https://agent.example.test/ ")
    assert config.agent_url() == "https://agent.example.test"


@pytest.mark.parametrize("value", [
    "http://10.0.0.5:24999",
    "http://agent.example.test",
    "https://agent.example.test/api",
    "https://agent.example.test?",
    "https://agent.example.test?x=1",
    "https://agent.example.test#frag",
    "https://user:secret-pw@agent.example.test",
    "https://agent.example.test:notaport",
    "ftp://agent.example.test",
    "https://",
])
def test_agent_url_refusals_never_echo_the_value(monkeypatch, value):
    monkeypatch.setenv("WATCHWIRE_AGENT_URL", value)
    with pytest.raises(ValueError) as info:
        config.agent_url()
    assert str(info.value) == AGENT_REFUSAL
    assert "secret-pw" not in str(info.value)


def test_relay_bearer_unset_blank_none_and_stripped(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_RELAY_BEARER", raising=False)
    assert config.relay_bearer() is None
    monkeypatch.setenv("WATCHWIRE_RELAY_BEARER", "   ")
    assert config.relay_bearer() is None
    monkeypatch.setenv("WATCHWIRE_RELAY_BEARER", " abc ")
    assert config.relay_bearer() == "abc"


FAKE_SECRETS = {
    "ADMIN_TOKEN": "fake-admin-token-0123456789abcdef0123",
    "RELAY_BEARER": "fake-relay-bearer-0123456789abcdef0123456789",
    "PROBE_BASIC_AUTH": "fake-user:fake-pass-0123456789abcdef",
    "MCP_BEARERS": "own-mcp=fake-own-bearer-0123456789abcdef",
}


@pytest.fixture
def no_secret_env(monkeypatch):
    for name in config.SECRET_NAMES:
        monkeypatch.delenv("WATCHWIRE_" + name, raising=False)


@pytest.mark.parametrize("name", config.SECRET_NAMES, ids=list(config.SECRET_NAMES))
def test_take_secrets_removes_all_and_serves_each(name, no_secret_env, monkeypatch):
    for key, value in FAKE_SECRETS.items():
        monkeypatch.setenv("WATCHWIRE_" + key, value)
    config.take_secrets()
    assert not any("WATCHWIRE_" + key in os.environ for key in config.SECRET_NAMES)
    assert config.secret(name) == FAKE_SECRETS[name]


def test_take_secrets_unset_name_reads_as_none(no_secret_env, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", FAKE_SECRETS["ADMIN_TOKEN"])
    monkeypatch.setenv("WATCHWIRE_RELAY_BEARER", FAKE_SECRETS["RELAY_BEARER"])
    config.take_secrets()
    assert config.secret("PROBE_BASIC_AUTH") is None


def test_taken_secret_ignores_later_environment(no_secret_env, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_RELAY_BEARER", FAKE_SECRETS["RELAY_BEARER"])
    config.take_secrets()
    monkeypatch.setenv("WATCHWIRE_RELAY_BEARER", "fake-relay-bearer-replaced-0123456789abcdef")
    assert config.relay_bearer() == FAKE_SECRETS["RELAY_BEARER"]


def test_untaken_secret_reads_environment(no_secret_env, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_ADMIN_TOKEN", FAKE_SECRETS["ADMIN_TOKEN"])
    assert config.secret("ADMIN_TOKEN") == FAKE_SECRETS["ADMIN_TOKEN"]


def test_taken_blank_probe_auth_is_none(no_secret_env, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_PROBE_BASIC_AUTH", "  ")
    config.take_secrets()
    assert config.probe_basic_auth() is None


def test_probe_auth_host_unset_blank_and_set(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_PROBE_AUTH_HOST", raising=False)
    assert config.probe_auth_host() is None
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", "   ")
    assert config.probe_auth_host() is None
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", " Probe.Example.Test ")
    assert config.probe_auth_host() == "probe.example.test"


def test_taken_probe_basic_auth_ignores_later_environment(no_secret_env, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_PROBE_BASIC_AUTH", FAKE_SECRETS["PROBE_BASIC_AUTH"])
    config.take_secrets()
    monkeypatch.setenv("WATCHWIRE_PROBE_BASIC_AUTH", "fake-user:replaced-0123456789abcdef")
    assert config.probe_basic_auth() == FAKE_SECRETS["PROBE_BASIC_AUTH"]


FAKE_FILE_SECRET = "  fake-file-secret-0123456789abcdef0123456789  \n"


@pytest.fixture
def clean_secret_file_env(monkeypatch):
    # setenv then delenv records each name, so teardown restores the pre-test state even when a test sets it.
    for name in config.SECRET_FILE_NAMES:
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


def test_secret_file_names_are_the_deploy_names():
    assert config.SECRET_FILE_NAMES == (
        "WATCHWIRE_ADMIN_TOKEN", "WATCHWIRE_RELAY_BEARER", "WATCHWIRE_PROBE_BASIC_AUTH",
        "WATCHWIRE_MCP_BEARERS", "GH_TOKEN",
    )
    assert config.SECRET_FILE_DIR == "/run/secrets"


def test_secret_file_non_blank_is_copied_stripped(tmp_path, clean_secret_file_env):
    (tmp_path / "GH_TOKEN").write_text(FAKE_FILE_SECRET, encoding="utf-8")
    config.load_secret_files(root=str(tmp_path))
    assert os.environ["GH_TOKEN"] == "fake-file-secret-0123456789abcdef0123456789"


def test_secret_file_never_overrides_an_environment_value(tmp_path, clean_secret_file_env, monkeypatch):
    (tmp_path / "WATCHWIRE_RELAY_BEARER").write_text(FAKE_FILE_SECRET, encoding="utf-8")
    monkeypatch.setenv("WATCHWIRE_RELAY_BEARER", "fake-env-value-0123456789abcdef0123456789")
    config.load_secret_files(root=str(tmp_path))
    assert os.environ["WATCHWIRE_RELAY_BEARER"] == "fake-env-value-0123456789abcdef0123456789"


def test_missing_secret_file_leaves_environment_and_logs_nothing(tmp_path, clean_secret_file_env, caplog):
    with caplog.at_level(logging.DEBUG):
        config.load_secret_files(root=str(tmp_path))
    assert not any(name in os.environ for name in config.SECRET_FILE_NAMES)
    assert caplog.records == []


def test_blank_secret_file_leaves_environment_and_logs_nothing(tmp_path, clean_secret_file_env, caplog):
    (tmp_path / "WATCHWIRE_ADMIN_TOKEN").write_text(" \n\t ", encoding="utf-8")
    with caplog.at_level(logging.DEBUG):
        config.load_secret_files(root=str(tmp_path))
    assert "WATCHWIRE_ADMIN_TOKEN" not in os.environ
    assert caplog.records == []


def test_directory_named_like_a_secret_is_skipped_without_a_log(tmp_path, clean_secret_file_env, caplog):
    (tmp_path / "WATCHWIRE_PROBE_BASIC_AUTH").mkdir()
    with caplog.at_level(logging.DEBUG):
        config.load_secret_files(root=str(tmp_path))
    assert "WATCHWIRE_PROBE_BASIC_AUTH" not in os.environ
    assert caplog.records == []


def test_unreadable_secret_file_warns_with_the_name_only(tmp_path, clean_secret_file_env, monkeypatch, caplog):
    path = str(tmp_path / "WATCHWIRE_RELAY_BEARER")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(FAKE_FILE_SECRET)
    real_open = builtins.open

    def failing_open(file, *args, **kwargs):
        if os.fspath(file) == path:
            raise OSError("permission denied")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", failing_open)
    with caplog.at_level(logging.WARNING):
        config.load_secret_files(root=str(tmp_path))
    assert "WATCHWIRE_RELAY_BEARER" not in os.environ
    assert [r.getMessage() for r in caplog.records] == ["secret file WATCHWIRE_RELAY_BEARER unreadable"]
    assert FAKE_FILE_SECRET.strip() not in caplog.text


def test_main_loads_secret_files_before_taking_secrets(monkeypatch):
    calls = []

    class Stop(Exception):
        pass

    def fake_take_secrets():
        calls.append("take_secrets")
        raise Stop()

    monkeypatch.setattr(config, "setup_logging", lambda: calls.append("setup_logging"))
    monkeypatch.setattr(config, "load_secret_files", lambda *a, **k: calls.append("load_secret_files"))
    monkeypatch.setattr(config, "take_secrets", fake_take_secrets)
    with pytest.raises(Stop):
        server.main()
    assert calls == ["setup_logging", "load_secret_files", "take_secrets"]


def test_debug_level_never_opens_the_libraries_that_log_bodies(monkeypatch, tmp_path):
    """At DEBUG the product's own logger moves and the SDK and stream libraries stay at the root's WARNING."""
    from watchwire_mcp import log_switch

    switch_file = tmp_path / "switch"
    switch_file.write_text("DEBUG\n", encoding="utf-8")
    monkeypatch.setattr(config, "_configured", False)
    monkeypatch.setattr(config, "_switch", None)
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: None)
    config.setup_logging(log_switch.Switch("WATCHWIRE", path=switch_file, interval=0, package="watchwire_mcp"))
    assert logging.getLogger("watchwire_mcp.server").getEffectiveLevel() == logging.DEBUG
    assert logging.getLogger("sse_starlette.sse").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("mcp.server.streamable_http").getEffectiveLevel() == logging.WARNING


def test_setup_logging_takes_the_start_level_from_the_setting(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_configured", False)
    monkeypatch.setattr(config, "_switch", None)
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: None)
    monkeypatch.setenv("WATCHWIRE_LOG_LEVEL", "debug")
    monkeypatch.setenv("WATCHWIRE_LOG_SWITCH", str(tmp_path / "switch"))
    config.setup_logging()
    assert logging.getLogger("watchwire_mcp").level == logging.DEBUG
    assert logging.getLogger().level == logging.WARNING



_ENV_AT_IMPORT = config.env


def test_a_config_reload_is_seen_inside_its_own_test(reload_config):
    assert reload_config(WATCHWIRE_HOSTS="laptop-1").env is not _ENV_AT_IMPORT


def test_after_a_config_reload_the_next_test_has_the_original_objects():
    # Runs after the test above and after every other reload in this file.
    assert config.env is _ENV_AT_IMPORT
    assert config.env is mcpcall_env()


def mcpcall_env():
    from watchwire_mcp import mcpcall
    return mcpcall.env
