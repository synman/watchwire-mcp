"""The server's log lines: an SDK record keeps its line and loses its text; the start line names the versions; a tool
call's lines name the tool and never an argument; a switch line can move the package."""

import importlib.metadata
import logging
import os
import re

import pytest

import log_checks
import mcp as mcp_sdk
from watchwire_mcp import config, log_switch, sdk

CANARY = "sk-CANARY-7f3a9e"
LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} %s \S+ pid=\d+ mcp library line withheld file=session\.py line=1 exception=none$")


def _set_up(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_configured", False)
    monkeypatch.setattr(config, "_switch", None)
    config.setup_logging(log_switch.Switch("WATCHWIRE", path=tmp_path / "switch", package="watchwire_mcp",
                                           interval=0))


def _sdk_record(level, args=(), exc_info=None):
    pathname = os.path.join(os.path.dirname(mcp_sdk.__file__), "shared", "session.py")
    make = logging.getLogRecordFactory()  # the factory the SDK's own records pass through
    return make("mcp.shared.session", level, pathname, 1, "client sent %s", args, exc_info)


@pytest.mark.parametrize("level,name", [(logging.WARNING, "WARNING"), (logging.ERROR, "ERROR")])
def test_an_sdk_record_keeps_its_line_and_loses_its_text(tmp_path, capsys, monkeypatch, level, name):
    with log_checks.fresh_root():
        _set_up(tmp_path, monkeypatch)
        sdk._withhold_sdk_text_everywhere()
        logging.getLogger().handle(_sdk_record(level, args=(CANARY,)))
    err = capsys.readouterr().err
    assert CANARY not in err, err
    lines = [line for line in err.splitlines() if "withheld" in line]
    assert len(lines) == 1 and re.match(LINE.pattern % name, lines[0]), err


def test_an_sdk_error_with_an_exception_prints_no_traceback_and_no_text(tmp_path, capsys, monkeypatch):
    try:
        raise ValueError(CANARY)
    except ValueError as exc:
        info = (type(exc), exc, exc.__traceback__)
    with log_checks.fresh_root():
        _set_up(tmp_path, monkeypatch)
        sdk._withhold_sdk_text_everywhere()
        logging.getLogger().handle(_sdk_record(logging.ERROR, args=(CANARY,), exc_info=info))
    err = capsys.readouterr().err
    assert CANARY not in err and "Traceback" not in err, err
    assert "ERROR" in err and "mcp library line withheld file=session.py line=1 exception=ValueError" in err, err


def test_start_line_names_the_server_version_and_the_sdk(tmp_path, monkeypatch, capsys):
    import types

    import uvicorn

    from watchwire_mcp import poller, server

    monkeypatch.setenv("WATCHWIRE_LOG_SWITCH", str(tmp_path / "switch"))
    monkeypatch.setattr(config, "_configured", False)
    monkeypatch.setattr(config, "_switch", None)
    monkeypatch.setattr(config, "missing_settings", lambda: [])
    monkeypatch.setattr(server, "admin_token", lambda: "x" * 32)
    monkeypatch.setattr(server, "Store", lambda *a, **k: None)
    monkeypatch.setattr(server, "build_http_app", lambda *a, **k: object())
    monkeypatch.setattr(poller, "patch_github", lambda: None)
    monkeypatch.setattr(poller, "patch_process", lambda *a, **k: None)
    monkeypatch.setattr(poller, "start_runtime", lambda *a, **k: None)
    monkeypatch.setattr(poller, "Poller", lambda *a, **k: types.SimpleNamespace(run=lambda stop, tick=15: None))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    with log_checks.fresh_root():
        server.main()
    sdk_version = importlib.metadata.version("mcp")
    lines = [line for line in capsys.readouterr().err.splitlines() if "start version=" in line]
    assert len(lines) == 1, lines
    assert re.search(r" INFO watchwire_mcp\.server pid=\d+ start version=%s sdk=%s$"
                     % (re.escape(config.VERSION), re.escape(sdk_version)), lines[0]), lines[0]


def test_a_switch_line_moves_the_package_and_not_the_root(tmp_path, monkeypatch):
    switch_file = tmp_path / "switch"
    switch_file.write_text("DEBUG\n", encoding="utf-8")
    monkeypatch.setattr(config, "_configured", False)
    monkeypatch.setattr(config, "_switch", None)
    with log_checks.fresh_root():
        config.setup_logging(log_switch.Switch("WATCHWIRE", path=switch_file, interval=0, package="watchwire_mcp"))
        assert logging.getLogger("watchwire_mcp.server").getEffectiveLevel() == logging.DEBUG
        assert logging.getLogger().level == logging.WARNING
        assert logging.getLogger("mcp").getEffectiveLevel() == logging.WARNING


def test_an_unknown_start_level_stops_the_server(monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_LEVEL", "LOUD")
    monkeypatch.setattr(config, "_configured", False)
    with pytest.raises(ValueError, match="unknown logging level"):
        config.setup_logging()


def test_a_line_of_the_server_reaches_the_real_stderr(tmp_path, capsys, monkeypatch):
    """The server's own setup writes its lines to the real stream, so a handler removed in setup fails here."""
    with log_checks.fresh_root():
        _set_up(tmp_path, monkeypatch)
        logging.getLogger("watchwire_mcp.server").warning("probe line %s", "x")
    err = capsys.readouterr().err
    assert re.search(r" WARNING watchwire_mcp\.server pid=\d+ probe line x$", err, re.M), err


def _tool_lines(caplog):
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "watchwire_mcp.server"]


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_each_kind_of_tool_checks_the_switch_and_writes_one_outcome_line(kind, monkeypatch, caplog):
    import asyncio

    from watchwire_mcp import server

    checks = []
    monkeypatch.setattr(config, "check_log_switch", lambda: checks.append(1))

    def plain():
        return "done"

    async def waited():
        return "done"

    wrapped = server.logged_tool(plain if kind == "sync" else waited)
    with caplog.at_level(logging.DEBUG, logger="watchwire_mcp.server"):
        result = wrapped() if kind == "sync" else asyncio.run(wrapped())
    assert result == "done" and checks == [1]
    name = "plain" if kind == "sync" else "waited"
    lines = _tool_lines(caplog)
    assert lines[0] == ("DEBUG", "tool %s call" % name), lines
    assert len(lines) == 2 and re.fullmatch(r"tool %s ok ms=\d+" % name, lines[1][1]) and lines[1][0] == "INFO", lines


def test_a_wrapped_failure_is_logged_by_the_type_of_its_cause(caplog):
    from watchwire_mcp import server

    def refused():
        try:
            raise KeyError(CANARY)
        except KeyError as exc:
            raise sdk.ToolError("refused") from exc

    with caplog.at_level(logging.DEBUG, logger="watchwire_mcp.server"), pytest.raises(sdk.ToolError):
        server.logged_tool(refused)()
    lines = _tool_lines(caplog)
    assert len(lines) == 2 and re.fullmatch(r"tool refused failed error=KeyError ms=\d+", lines[1][1]), lines
    assert CANARY not in caplog.text


def test_setup_removes_a_root_handler_the_sdk_left(tmp_path, monkeypatch):
    with log_checks.fresh_root():
        left = logging.StreamHandler()
        logging.getLogger().addHandler(left)
        _set_up(tmp_path, monkeypatch)
        assert left not in logging.getLogger().handlers


def test_each_poller_tick_checks_the_switch(monkeypatch):
    import threading
    import types

    from watchwire_mcp import poller

    checks = []
    monkeypatch.setattr(config, "check_log_switch", lambda: checks.append(1))
    stop = threading.Event()
    pool = types.SimpleNamespace(shutdown=lambda **kwargs: None)
    one = types.SimpleNamespace(step=stop.set, beat=lambda: None, _chat_pool=pool, _record_pool=pool)
    poller.Poller.run(one, stop, tick=0)
    assert checks == [1]
