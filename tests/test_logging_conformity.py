"""The logging this server owes, proven on its real code. Fitted from the logging kit's template.

Carried beside `tests/log_reader.py`, `tests/log_checks.py` and `tests/log_bounds.py`, each copied whole.
Blocks kept: static (read from disk), content (one real tool call, no switch), switch (the level flip on the
real switch, in this process and in a child process, and at the next start of the pusher) and bounded (the
logs stay under their cap, count and age). Blocks left out, each with its reason beside where it stood:
registered and http entries (there is no such entry here), stdio content (the server speaks HTTP only), the
SDK server-library check (it drives a stdio server only), the bound settings (the shipped rotation and the
supervisor set the bounds, not this program), the program's own handler, a shared file and a per-name folder
(one long-running process owns its one log, and nothing makes a folder per name).

A red here is fixed in the product. An exemption names its reason on the same line.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import http.client
import json
import logging
import os
import plistlib
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

import log_bounds
import log_checks
import log_reader
from watchwire_mcp import config, log_switch, server
from watchwire_mcp.store import Store

ROOT = Path(__file__).resolve().parent.parent
_log = logging.getLogger("tests.conformity")  # the tests' own logger, outside the product's package
PACKAGE = "watchwire_mcp"  # the package's own logger, never the root
LEVEL_SETTING = "WATCHWIRE_LOG_LEVEL"
SWITCH_SETTING = "WATCHWIRE_LOG_SWITCH"
# The decorator that marks an entry point: each `@mcp.tool(...)` in build_server.
ENTRY_DECORATORS = frozenset({"tool"})
# The decorator that logs each call of the tool under it, so a tool that wears it owes no line of its own.
LOGGED_DECORATORS = frozenset({"logged_tool"})
# The switch lists no library: the SDK loggers stay at the root's WARNING, as the SDK's own text is withheld.
LISTED_LIBRARIES: tuple[str, ...] = ()
REGISTRARS: frozenset[str] = frozenset()
# Nothing installs a wrapper: each tool carries the decorator. Its name is the line writer the check holds.
INSTALL = ""
INSTALL_ARGUMENT = ""
LOGGING_WRAPPERS = frozenset({"logged_tool"})
LINE_WRITERS: frozenset[str] = frozenset()
BOUNDING_HELPERS: frozenset[str] = frozenset()
CAPPED_BY_CALL: frozenset[str] = frozenset()

# Allowances: "path:line name" or "path name", with the reason as the value.
NO_LOGGER_NEEDED: dict[str, str] = {
    'watchwire_mcp/adapters/aem_pipeline.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/akamai_activation.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/crashlytics.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/github.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/jira.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/kb.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/mail.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/presence.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/process.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/servicenow.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/smoke_pack.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/snow_approvals.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/stash.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/adapters/venafi_certificate.py': 'an adapter: it raises its errors to engine.poll_watches, which logs each failed poll',
    'watchwire_mcp/digest.py': 'a text helper: it masks text and swallows no error; its callers log what they do with it',
    'watchwire_mcp/watch.py': 'the watch record and its checks: pure logic that raises ValueError to the tool, which logs the failed call',
}
PRINTS_TO_STDOUT: dict[str, str] = {
    "pusher/watch_push.py dry_run": "the dry-run CLI's own result line per check, on stdout: its output, not a status line",
    "watchwire_mcp/mcpcall.py": "the command line's own reply: one JSON answer on stdout for the caller that ran it",
}
PROPAGATE_OFF: dict[str, str] = {}
UNLOGGED_ENTRIES: dict[str, str] = {
    "watchwire_mcp/mcpcall.py __main__": "a command line: its one JSON reply is its stdout, and a failed call ends it with a traceback on stderr",
}
SILENT_BY_DESIGN: dict[str, str] = {
    "pusher/watch_push.py glob_state": "a file that vanishes or cannot be read is skipped by design: the scan goes on with the next file",
    "pusher/watch_push.py json_above": "a line that cannot be read is skipped by design: the scan goes on with the next line",
    "watchwire_mcp/checks.py <module>": "an import fallback to the module's older name: the same check runs on either, and nothing failed",
    "watchwire_mcp/sdk.py <module>": "an import fallback to the other SDK line: nothing failed, the installed SDK is the one used",
    "watchwire_mcp/poller.py step": "a cursor or watch that is gone mid-step is skipped by design: the step goes on with the next one",
    "watchwire_mcp/poller.py step #2": "a cursor or watch that is gone mid-step is skipped by design: the step goes on with the next one",
    "watchwire_mcp/poller.py step #3": "a cursor or watch that is gone mid-step is skipped by design: the step goes on with the next one",
    "watchwire_mcp/poller.py step #4": "a cursor or watch that is gone mid-step is skipped by design: the step goes on with the next one",
    "watchwire_mcp/server.py _pass_capped": "the app's own answer to a cut exchange, and any error it raises on it, is dropped by design: this layer already answered",
}
QUIET_OUTSIDE_CALLS: dict[str, str] = {
    "watchwire_mcp/adapters/github.py default_call": "the default transport: it returns the reply or raises, and engine.poll_watches logs the failed poll",
    "watchwire_mcp/adapters/http_probe.py default_call": "the default transport: it returns the reply or raises, and engine.poll_watches logs the failed poll",
    "watchwire_mcp/mcpcall.py _post": "one HTTP post of a tool call: a failure raises to the caller of Client.call, which logs it",
    "watchwire_mcp/store.py _conn": "opens the store's SQLite connection: a failure raises to the caller, whose tool or poll failure line logs it",
}
# The places that set logging up, when the project has more than one program: the program each sets up.
SETUPS: dict[str, str] = {
    "watchwire_mcp/log_switch.py": "watchwire-mcp and watchwire-push: Switch.start is the one setup both programs run",
}
# Files appended to with no helper, keyed "path target", the target as the code writes it. The reason
# says what bounds the file, such as the shipped rotation config.
APPENDS_ALLOWED: dict[str, str] = {}

# The product: the server's package and the pusher's program. Not in scope: deploy/rotate_log.py (a script its own
# timer runs, with its own tests), outside/ and pusher/probes/ (separate CLIs the pusher does not import), examples/
# and evaluations/ (not served).
FILES = [f for f in log_reader.python_files(ROOT) if f.startswith("watchwire_mcp/") or f == "pusher/watch_push.py"]
SILENT_BY_DESIGN.update(
    {f"{f} handleError": "its line could not be written, so its report is all there is"
     for f in FILES if f.endswith("log_switch.py")}
)  # fmt: skip


def _tree(name: str) -> ast.Module:
    return log_reader._tree(ROOT, name)


def _keys(item: str) -> tuple[str, str, str]:
    """The finding, its place and its "path name": the spellings an allowance may use, the whole file left out."""
    where, _, function = item.partition(" ")
    path, _, line = where.rpartition(":")
    if not line.isdigit():  # a bare file name, from a finder that lists files: the file is the whole key
        return item, where, where
    if not function:
        holders = [f for f in log_reader._functions(_tree(path)) if f.lineno <= int(line) <= f.end_lineno]
        function = max(holders, key=lambda f: f.lineno).name if holders else "<module>"
    return item, where, f"{path} {function}"


def _spellings(found: list[str], counted: bool) -> list[tuple[str, set[str]]]:
    """Each finding with its keys. With `counted`, the second finding of one name in a file is "path name #2"."""
    out, seen = [], {}
    for item in found:
        item_, where, name = _keys(item)
        seen[name] = seen.get(name, 0) + 1
        if counted and seen[name] > 1:
            name = f"{name} #{seen[name]}"
        out.append((item, {item_, where, name}))
    return out


def _beyond(found: list[str], allowed: dict[str, str], counted: bool = False) -> list[str]:
    return [item for item, keys in _spellings(found, counted) if not (keys | {item.split(":")[0]}) & set(allowed)]


def _stale(allowed: dict[str, str], *found: list[str], whole_file: bool = False, counted: bool = False) -> list[str]:
    """The keys of `allowed` that name none of the findings. Each list is counted on its own."""
    keys = {key for one in found for _, spelled in _spellings(one, counted) for key in spelled}
    if whole_file:
        keys |= {item.split(":")[0] for one in found for item in one}
    return sorted(set(allowed) - keys)


def _covered() -> list[str]:
    """The entries the wrapper installed by a call logs for."""
    return log_reader.covered_by_install(ROOT, FILES, ENTRY_DECORATORS, INSTALL, INSTALL_ARGUMENT)


def _unlogged_decorated() -> list[str]:
    found = log_reader.unlogged_entries(ROOT, FILES, ENTRY_DECORATORS, LOGGED_DECORATORS, line_writers=LINE_WRITERS)
    return [item for item in found if item not in _covered()]


def _unlogged_entries() -> list[list[str]]:
    """Every entry with no line, one list for each form, as its own test reads it."""
    return [
        _unlogged_decorated(),
        log_reader.unlogged_mains(ROOT, FILES, line_writers=LINE_WRITERS),
    ]


def _outside_calls() -> list[str]:
    return log_reader.unlogged_outside_calls(ROOT, FILES, LOGGED_DECORATORS, line_writers=LINE_WRITERS)


def _quiet_named() -> list[str]:
    """The named line writers and wrappers that write no line, or are not in the project."""
    return log_reader.quiet_named(ROOT, FILES, LINE_WRITERS, LOGGING_WRAPPERS | LOGGED_DECORATORS)


def _sinks(allowed: frozenset[str]) -> list[str]:
    return log_reader.unbounded_sinks(ROOT, FILES, bounded_by=BOUNDING_HELPERS, allowed=allowed,
                                      capped_by_call=CAPPED_BY_CALL)  # fmt: skip


# >>> static
# --- static: read from disk ---------------------------------------------------------------------


def test_the_reader_saw_the_project():
    """A scan that read nothing passes everything."""
    assert FILES, "no product file was read"
    assert any(log_reader._functions(_tree(f)) for f in FILES), "no function was read in any product file"


def test_the_product_logs_at_all():
    assert any(log_reader.log_calls(_tree(f), LINE_WRITERS) for f in FILES), "no log call in the project"


def test_every_module_has_a_logger():
    found = log_reader.modules_without_logger(ROOT, FILES, line_writers=LINE_WRITERS)
    assert _beyond(found, NO_LOGGER_NEEDED) == []


def test_no_log_call_builds_its_message_early():
    """An f-string, `%`, `+` or `.format` in a log call is paid even when the level is off."""
    assert log_reader.eager_log_calls(ROOT, FILES) == []


def test_nothing_prints_to_stdout():
    assert _beyond(log_reader.prints(ROOT, FILES), PRINTS_TO_STDOUT) == []


def test_nothing_turns_logging_off():
    assert log_reader.disable_calls(ROOT, FILES) == []
    assert _beyond(log_reader.propagate_off(ROOT, FILES), PROPAGATE_OFF) == []


# >>> entry: decorated
# A decorator marks the entry, such as `@mcp.tool()`.
def test_every_entry_point_writes_a_line():
    assert log_reader.entry_functions(ROOT, FILES, ENTRY_DECORATORS), "no decorated entry: check ENTRY_DECORATORS"
    assert _beyond(_unlogged_decorated(), UNLOGGED_ENTRIES, counted=True) == []


# <<< entry: decorated


# >>> entry: programs
# A program entry: an `if __name__ == "__main__":` guard.
def test_every_program_writes_a_line():
    assert log_reader.main_programs(ROOT, FILES), "no __main__ guard was found"
    found = log_reader.unlogged_mains(ROOT, FILES, line_writers=LINE_WRITERS)
    assert _beyond(found, UNLOGGED_ENTRIES, counted=True) == []


# <<< entry: programs


def _module_tree(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def _is_a_program(path):
    return any(isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
               and isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__"
               for node in _module_tree(path).body)


def _names_its_logger_by_module_name(path):
    return any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "getLogger"
               and any(isinstance(arg, ast.Name) and arg.id == "__name__" for arg in node.args)
               for node in ast.walk(_module_tree(path)))


def test_every_program_names_its_logger_in_words():
    """Run as a program a module is `__main__`, so a logger named by `__name__` there sits outside the
    package's logger: its level and its switch never reach it."""
    programs = [path for folder in ("watchwire_mcp", "pusher") for path in sorted((ROOT / folder).rglob("*.py"))
                if _is_a_program(path)]
    assert len(programs) >= 3, [str(path.relative_to(ROOT)) for path in programs]
    assert [str(path.relative_to(ROOT)) for path in programs if _names_its_logger_by_module_name(path)] == []

# (no `entry: registered` block: no call registers a tool, each one is a decorator)
# (no `entry: http` block: no class here has a do_GET-style handler method, the server is an ASGI app)


# (no `entry: installed wrapper` block: no call installs a wrapper; each tool carries `logged_tool`, and the
#  decorated-entry check above holds every tool to it)


def test_each_named_line_writer_and_wrapper_writes_a_line():
    assert _quiet_named() == []


def test_no_error_is_swallowed_without_a_line():
    found = log_reader.unlogged_handlers(ROOT, FILES, line_writers=LINE_WRITERS)
    assert _beyond(found, SILENT_BY_DESIGN, counted=True) == []


def test_every_call_out_of_the_process_writes_a_line():
    assert _beyond(_outside_calls(), QUIET_OUTSIDE_CALLS, counted=True) == []


def test_logging_is_set_up_once_in_each_program():
    """One setup needs no allowance. With more, SETUPS names the program of each, one setup apiece."""
    found = log_reader.program_setups(ROOT, FILES)
    assert len(set(SETUPS.values())) == len(SETUPS), "SETUPS names one setup per program: two name the same one"
    if len(found) > 1:
        assert _beyond(found, SETUPS) == [], "name in SETUPS the program each setup belongs to"
    for key in SETUPS:
        assert len([item for item in found if key in (*_keys(item), item.split(":")[0])]) <= 1, (key, found)


def test_no_log_file_grows_without_a_bound():
    assert _sinks(frozenset(APPENDS_ALLOWED)) == []


def test_the_level_and_switch_settings_are_named_in_code():
    named = log_reader.level_settings(ROOT, FILES)
    missing = [s for s in (LEVEL_SETTING, SWITCH_SETTING) if not log_reader.names_setting(named, s)]
    assert missing == [], named


def test_the_level_and_switch_settings_are_named_in_the_readme():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert LEVEL_SETTING in readme and SWITCH_SETTING in readme, "the README must say how to flip the level"


def test_every_allowance_is_still_true():
    modules = log_reader.modules_without_logger(ROOT, FILES, line_writers=LINE_WRITERS)
    handlers = log_reader.unlogged_handlers(ROOT, FILES, line_writers=LINE_WRITERS)
    assert _stale(NO_LOGGER_NEEDED, modules, whole_file=True) == []
    assert _stale(PRINTS_TO_STDOUT, log_reader.prints(ROOT, FILES), whole_file=True) == []
    assert _stale(PROPAGATE_OFF, log_reader.propagate_off(ROOT, FILES)) == []
    assert _stale(UNLOGGED_ENTRIES, *_unlogged_entries(), counted=True) == []
    assert _stale(SILENT_BY_DESIGN, handlers, counted=True) == []
    assert _stale(QUIET_OUTSIDE_CALLS, _outside_calls(), counted=True) == []
    assert _stale(SETUPS, log_reader.program_setups(ROOT, FILES), whole_file=True) == []
    allowed = frozenset(APPENDS_ALLOWED)
    assert [key for key in sorted(allowed) if _sinks(allowed - {key}) == _sinks(allowed)] == []
    reasons = [*NO_LOGGER_NEEDED.values(), *PRINTS_TO_STDOUT.values(), *PROPAGATE_OFF.values()]
    reasons += [*UNLOGGED_ENTRIES.values(), *SILENT_BY_DESIGN.values(), *QUIET_OUTSIDE_CALLS.values()]
    reasons += [*SETUPS.values(), *APPENDS_ALLOWED.values()]
    assert all(reasons), "each allowance names its reason"


# <<< static


# >>> content
# --- content: one real operation, no switch -------------------------------------------------------


@pytest.fixture
def logging_set_up(tmp_path, monkeypatch):
    """The server's own setup on a fresh root logger, so lines are read as its handlers render them."""
    monkeypatch.setenv(SWITCH_SETTING, str(tmp_path / "switch"))  # no test reads a live switch
    monkeypatch.setattr(config, "_configured", False)
    monkeypatch.setattr(config, "_switch", None)
    with log_checks.fresh_root():
        _set_up_logging()
        yield


def test_no_secret_or_message_text_reaches_a_line_at_debug(logging_set_up):
    log_checks.no_canary(_operation, PACKAGE)


def test_no_single_argument_reaches_a_line_at_debug(logging_set_up):
    run, names, others = _arguments()
    log_checks.no_argument_reaches_a_line(run, names, PACKAGE, others=others)


def test_no_secret_reaches_stderr_when_a_line_cannot_be_written(logging_set_up):
    log_checks.no_canary_on_sink_failure(_operation, logger_name=PACKAGE)


def test_an_input_cannot_forge_a_log_line(logging_set_up):
    log_checks.one_record_per_input(lambda text: _operation((text,) * 4), PACKAGE)


def test_a_full_disk_does_not_fail_the_operation(logging_set_up):
    log_checks.survives_broken_sink(_quiet_operation, PACKAGE)


def _quiet_operation():
    _operation(("a", "b", "c", "d"))


# (no `content: stdio` block: the server speaks HTTP only)
# (no `content: server library` block: its check drives a stdio server only; the SDK text rule is proven
#  on real SDK records in tests/test_server_logging.py)
# <<< content


# >>> switch
# --- switch: the level flip on the real switch ----------------------------------------------------


@pytest.fixture
def switch(tmp_path, monkeypatch):
    """The server's own switch, pointed at a file in tmp_path. Returns (re-read call, file, advance, clock)."""
    path = tmp_path / "switch"
    monkeypatch.setenv(SWITCH_SETTING, str(path))
    monkeypatch.setattr(config, "_configured", False)
    monkeypatch.setattr(config, "_switch", None)
    with log_checks.fresh_root():
        check, advance, clock = _fit_switch(path)
        yield check, path, advance, clock


# >>> switch: running process
# The level flip, form one: the server is the one long-running process.
def test_debug_flips_on_and_off_with_no_restart(switch):
    check, path, _advance, _clock = switch
    log_checks.flips_without_restart(check, path, PACKAGE, poke=_flip_operation)


def _flip_operation():
    _operation(("a", "b", "c", "d"))


def test_a_running_process_flips_from_outside(tmp_path):
    path = tmp_path / "switch"
    start, poke = _child(path)
    log_checks.flips_in_a_child(start, poke, path)


# <<< switch: running process


# >>> switch: next start
# The level flip, form two: the pusher is a CLI run once per cycle, so each start reads the switch.
def test_the_next_start_reads_the_switch(tmp_path):
    path = tmp_path / "switch"
    argv, env, stdin = _program(path)
    log_checks.next_start_reads_the_switch(argv, env, path, stdin=stdin)


def test_each_start_writes_one_audit_line(tmp_path):
    path = tmp_path / "switch"
    argv, env, stdin = _program(path)
    log_checks.each_start_writes_one_audit_line(argv, env, path, stdin=stdin)


# <<< switch: next start


def test_no_switch_value_silences_a_warning_or_an_error(switch):
    check, path, _advance, _clock = switch
    log_checks.never_silences_errors(check, path, PACKAGE)


def test_a_bare_switch_line_stays_in_the_package(switch):
    check, path, _advance, _clock = switch
    log_checks.bare_debug_stays_in_the_package(check, path, PACKAGE)


def test_a_switch_line_cannot_move_a_library_the_product_did_not_list(switch):
    check, path, _advance, _clock = switch
    log_checks.refuses_an_unlisted_logger(check, path, PACKAGE, LISTED_LIBRARIES)


def test_a_raised_level_reverts_by_itself(switch):
    check, path, advance, clock = switch
    log_checks.reverts_by_itself(check, path, advance, PACKAGE, clock=clock)


# <<< switch


# >>> bounded
# --- bounded: no log grows for ever ---------------------------------------------------------------
# Two ways this product's logs are bounded, and each has its block: the systemd unit holds the server's
# stderr in one file that the shipped rotation (deploy/rotate_log.py, run hourly by its timer) caps, and the
# compose example caps its json-file driver. The rotation block below is the shipped one.

LOG_FILE = "watchwire-mcp.log"  # the file the systemd unit appends stderr to
ROTATE_SCRIPT = ROOT / "deploy" / "rotate_log.py"
CAP, KEPT, AGE_DAYS = 4096, 3, 14  # small limits for a test
BOUND_SETTINGS = ("WATCHWIRE_LOG_MAX_BYTES", "WATCHWIRE_LOG_KEEP", "WATCHWIRE_LOG_MAX_DAYS")


@pytest.fixture
def small_bounds(monkeypatch):
    for setting, value in zip(BOUND_SETTINGS, (CAP, KEPT, AGE_DAYS)):
        monkeypatch.setenv(setting, str(value))


# >>> bounded: shipped config
# The shipped rotation: deploy/rotate_log.py, run by the timer as the unit's oneshot service does. The shape
# that bounds it: copy and truncate in place, keep KEPT gzipped copies, delete any older than AGE_DAYS.
def _rotate_once(path):
    subprocess.run([sys.executable, str(ROTATE_SCRIPT), str(path)], check=True, timeout=60)


def test_the_shipped_rotation_bounds_the_log(tmp_path, small_bounds):
    path = tmp_path / LOG_FILE
    log_bounds.caps_at_start(lambda: _rotate_once(path), path, CAP, KEPT, AGE_DAYS,
                             ignore=(LOG_FILE + ".rotate.lock",))


def test_the_next_line_lands_in_the_new_file(tmp_path, small_bounds):
    path = tmp_path / LOG_FILE
    log_bounds.rotation_lands_in_new_file(_rotated_writer(path), path, rotate=_rotate_once)


# <<< bounded: shipped config


# >>> bounded: job stream
# Each job file named here sends a job's stdout or stderr into a file, and the program it starts does
# not bound that file. The rotation the repo ships beside it does, as a second job, while the first
# holds the file open. So each check writes through the supervisor's open stream, then runs that
# rotation as its own job file starts it. A rotation that names another file than the stream's leaves
# the stream's file whole, and the check reads red.
STREAM_JOBS = {
    "deploy/watchwire-mcp.service": "deploy/watchwire-logrotate.service",
    "outside/outside-check.plist.example": "outside/outside-check-rotate.plist.example",
    "pusher/watchwire-push.plist.example": "pusher/watchwire-push-rotate.plist.example",
    "pusher/watchwire-push.service.example": "pusher/watchwire-push-rotate.service.example",
}


def test_every_job_file_that_sends_a_stream_to_a_file_is_checked():
    assert sorted({found.where.split(":")[0] for found in _redirects()}) == sorted(STREAM_JOBS)


@pytest.mark.parametrize("job", sorted(STREAM_JOBS))
def test_the_job_stream_file_stays_bounded(job, tmp_path, small_bounds):
    began = time.monotonic()
    start, paths = _job_start(job, tmp_path)
    for path in paths:
        # parts=2: each start is a new process, and two parts reach the cap in the fewest starts.
        log_bounds.stream_stays_bounded(start, path, CAP, kept=KEPT, parts=2)
    _log.debug("job stream check: %s, %d stream file(s), %d starts of its rotation in %.2f s",
               job, len(paths), start.runs, time.monotonic() - began)


# <<< bounded: job stream


# >>> bounded: supervisor
# The compose example's json-file block holds the server's stderr: size and kept count, no age by driver.
UNIT_FILE = "deploy/compose.example.yaml"
UNIT_KIND = "compose"


def test_the_supervisor_bounds_the_log():
    found = log_bounds.config_bounds((ROOT / UNIT_FILE).read_text(encoding="utf-8"), UNIT_KIND)
    assert [(one.paths, one.missing) for one in found if one.missing] == []


# <<< bounded: supervisor
# (no `bounded: settings`, `bounded: own handler`, `bounded: shared file` or `bounded: per name` blocks: the
#  bounds are set by the shipped rotation and the compose example, not by the program; one long-running
#  process owns the one log; and nothing makes a folder per name)
# <<< bounded


# --- fit these to the project ----------------------------------------------------------------------


def _set_up_logging():
    config.setup_logging()


def _operation(inputs):
    """One real tool call with external calls faked: the watch is added to a store in a temp folder."""
    owner = inputs[0]
    _call("watch_add", {"watch_id": "w-" + str(len(owner)), "source": "jira", "target": {"key": "X-1"},
                        "owner": owner, "confirmed": True})


def _call(name, arguments):
    """Calls the tool the way the SDK does, through the server's own logging wrapper. A refusal is not raised."""
    with tempfile.TemporaryDirectory() as folder:
        mcp = server.build_server(Store(os.path.join(folder, "w.db")))
        try:
            return asyncio.run(mcp.call_tool(name, arguments))
        except Exception:  # the refusal's text is the caller's and never a line; only its name and type are logged
            return None


def _arguments():
    def run(**arguments):
        _call("watch_add", {"source": "jira", "target": {"key": "X-1"}, "confirmed": True, **arguments})

    names = ("watch_id", "owner", "instructions")
    others = {"source": "jira", "target": {"key": "X-1"}}
    return run, names, others


def _fit_switch(switch_file: Path):
    """The server's own setup on a switch file, with interval 0 and a clock this test can move forward."""
    offset = [0.0]

    def clock():
        return time.time() + offset[0]

    def advance(seconds):
        offset[0] += seconds

    switch = log_switch.Switch("WATCHWIRE", path=switch_file, interval=0, clock=clock, package=PACKAGE)
    config._configured = False
    config._switch = None
    config.setup_logging(switch)
    return config.check_log_switch, advance, clock


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _server_env(switch_file: Path, port: int) -> dict:
    env = log_checks.Env((key, value) for key, value in os.environ.items() if not key.startswith("WATCHWIRE_"))
    env.update(WATCHWIRE_HOSTS="node-a,node-b", WATCHWIRE_SENDER="watchwire-relay@node-b",
               WATCHWIRE_OWNER="ops@node-a", WATCHWIRE_ADMIN_TOKEN="test-token-" + "1" * 21,
               WATCHWIRE_PORT=str(port), WATCHWIRE_BIND="127.0.0.1", WATCHWIRE_DB=str(switch_file.parent / "w.db"),
               WATCHWIRE_LOG_SWITCH=str(switch_file), WATCHWIRE_LOG_LEVEL="INFO",
               WATCHWIRE_ALLOWED_HOSTS=f"127.0.0.1:{port}")
    return env


def _child(switch_file: Path):
    """(start, poke): start() is the real server in a new process, poke() sends it one real tool call."""
    port = _free_port()

    def start():
        return subprocess.Popen([sys.executable, "-m", "watchwire_mcp.server"], cwd=ROOT,
                                env=_server_env(switch_file, port), stdin=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)

    def poke():
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "watch_sources", "arguments": {}}})
        deadline = time.monotonic() + 30
        while True:  # the server takes a moment to listen; a refused connection is retried, nothing else is
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("POST", "/mcp", body, {"Content-Type": "application/json",
                                                     "Accept": "application/json, text/event-stream",
                                                     "Authorization": "Bearer test-token-" + "1" * 21})
                break
            except ConnectionRefusedError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        conn.getresponse().read()
        conn.close()

    return start, poke


def _program(switch_file: Path):
    """(argv, env, stdin) for one start of the pusher's dry run, a CLI that reads the switch once."""
    folder = switch_file.parent
    config_file, checks_file = folder / "pusher.json", folder / "checks.json"
    config_file.write_text((ROOT / "pusher" / "pusher.example.json").read_text(encoding="utf-8"), encoding="utf-8")
    absent = {"name": "absent", "kind": "heartbeat_file", "path": "~/.watchwire-logfit-absent.json", "max_age": 300}
    checks_file.write_text(json.dumps([absent]), encoding="utf-8")  # one check, no network: its file is absent
    argv = [sys.executable, str(ROOT / "pusher" / "watch_push.py"), "--config", str(config_file),
            "--dry-run", "--checks", str(checks_file)]
    env = log_checks.Env(os.environ, WATCHWIRE_PUSH_LOG_SWITCH=str(switch_file))
    return argv, env, None


def _rotated_writer(path: Path):
    """Writes one line through an open append handle, as the systemd unit holds the file it appends to."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)

    def write(text: str):
        os.write(fd, (text + "\n").encode("utf-8"))

    return write


# >>> bounded: job stream
@functools.cache
def _redirects():
    return tuple(log_reader.job_redirects(ROOT))


def _job_command(name):
    """(the words of the command, the names it sets in the environment) of one shipped job file."""
    text = (ROOT / name).read_text(encoding="utf-8")
    if name.endswith(".plist.example"):
        job = plistlib.loads(text.encode("utf-8"))
        return list(job["ProgramArguments"]), sorted(job.get("EnvironmentVariables", {}))
    rows = text.splitlines()
    (command,) = [row.split("=", 1)[1] for row in rows if row.startswith("ExecStart=")]
    names = sorted(row.split("=", 2)[1] for row in rows if row.startswith("Environment="))
    return shlex.split(command), names


def _job_start(job, folder):
    """(start, the stream files of one job): `start(stream)` is one run of the rotation shipped for that job."""
    targets = sorted({found.target for found in _redirects() if found.where.split(":")[0] == job})
    assert targets, f"{job} sends no stream to a file"
    paths = {}
    for number, target in enumerate(targets):  # a folder each: the check counts every file beside the log
        (folder / f"stream{number}").mkdir()
        paths[target] = folder / f"stream{number}" / "job.log"
    # The install guide names deploy/rotate_log.py as <rotate-script-path>; deploy.sh renders the @TOKENS@.
    words = {"<python-path>": sys.executable, "@PYTHON@": sys.executable, "<rotate-script-path>": str(ROTATE_SCRIPT),
             "@APP_DIR@/deploy/rotate_log.py": str(ROTATE_SCRIPT), **{target: str(path) for target, path in paths.items()}}
    command, names = _job_command(STREAM_JOBS[job])
    unknown = [word for word in command if word not in words]
    assert not unknown, f"{STREAM_JOBS[job]} names {unknown}, which no stream of {job} goes to"
    assert names == sorted(BOUND_SETTINGS), f"{STREAM_JOBS[job]} sets {names}"
    argv = [words[word] for word in command]
    environ = log_checks.Env((name, os.environ[name]) for name in names)  # the test's small limits, nothing else

    def start(stream):
        start.runs += 1
        done = subprocess.run(argv, env=environ, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        assert done.returncode == 0, f"the rotation ended {done.returncode}: {done.stdout[-300:]}"

    start.runs = 0
    return start, list(paths.values())


# <<< bounded: job stream
