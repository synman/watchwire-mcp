"""deploy/rotate_log.py: one test per state-model row and per invariant. Temp dirs only, no network."""

import fcntl
import gzip
import importlib.util
import os
import re
import stat
import subprocess
import sys
import time

import log_checks
import pytest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(APP_DIR, "deploy", "rotate_log.py")
DAY = 86400
SETTING_NAMES = ("WATCHWIRE_LOG_MAX_BYTES", "WATCHWIRE_LOG_KEEP", "WATCHWIRE_LOG_MAX_DAYS")


@pytest.fixture(scope="module")
def rot():
    spec = importlib.util.spec_from_file_location("rotate_log", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch):
    for name in SETTING_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def logdir(tmp_path):
    return tmp_path


def run_cli(*args, env=None):
    """The script as a subprocess under python -I, the way a timer runs it."""
    full = log_checks.Env(os.environ)
    for name in SETTING_NAMES:
        full.pop(name, None)
    full.update(env or {})
    return subprocess.run([sys.executable, "-I", SCRIPT, *args], capture_output=True, text=True, env=full)


def listing(directory):
    """The directory's names, sorted, without the lock files a run leaves in place."""
    return sorted(name for name in os.listdir(directory) if not name.endswith(".rotate.lock"))


def write_gz(path, payload, mtime=None):
    with gzip.open(path, "wb") as fh:
        fh.write(payload)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_defaults_are_the_documented_numbers(rot):
    assert rot.DEFAULT_MAX_BYTES == 10485760
    assert rot.DEFAULT_KEEP == 5
    assert rot.DEFAULT_MAX_DAYS == 14


def test_missing_log_is_nothing_done_exit_0(logdir):
    done = run_cli(str(logdir / "absent.log"))
    assert done.returncode == 0
    assert os.listdir(logdir) == []


def test_symlink_is_refused_exit_2_and_untouched(logdir):
    target = logdir / "real.log"
    target.write_bytes(b"keep me\n")
    link = logdir / "watchwire-mcp.log"
    link.symlink_to(target)
    done = run_cli(str(link), env={"WATCHWIRE_LOG_MAX_BYTES": "1"})
    assert done.returncode == 2
    assert len(done.stderr.strip().splitlines()) == 1
    assert target.read_bytes() == b"keep me\n"
    assert listing(logdir) == ["real.log", "watchwire-mcp.log"]


def test_directory_is_refused_exit_2(logdir):
    sub = logdir / "dir.log"
    sub.mkdir()
    done = run_cli(str(sub))
    assert done.returncode == 2
    assert "not a regular file" in done.stderr


@pytest.mark.parametrize("bad", ["0", "abc", "-1", "1.5", ""])
def test_a_bad_setting_warns_once_and_uses_the_default(logdir, bad):
    log = logdir / "w.log"
    log.write_bytes(b"x" * 10)
    for n in range(1, 7):
        write_gz(logdir / f"w.log.{n}.gz", b"old", mtime=time.time())
    done = run_cli(str(log), env={"WATCHWIRE_LOG_KEEP": bad})
    assert done.returncode == 0, done.stderr
    warnings = [line for line in done.stderr.splitlines() if line.startswith("WARNING")]
    assert len(warnings) == 1
    assert "WATCHWIRE_LOG_KEEP" in warnings[0] and "using the default 5" in warnings[0]
    # the default keep of 5 applies: .6 is counted out, .5 stays
    assert "removed w.log.6.gz reason=count" in done.stderr
    assert (logdir / "w.log.5.gz").exists()


def test_a_long_bad_value_is_cut_to_40_characters_in_the_warning(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "9" * 60 + "x")
    log = logdir / "w.log"
    log.write_bytes(b"small\n")
    assert rot.main([str(log)]) == 0
    warning = capsys.readouterr().err.strip()
    assert warning.startswith("WARNING WATCHWIRE_LOG_MAX_BYTES=")
    assert "9" * 41 not in warning
    assert "using the default 10485760" in warning
    assert not (logdir / "w.log.1.gz").exists()


def test_under_cap_is_not_rotated(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "100")
    log = logdir / "w.log"
    log.write_bytes(b"short\n")
    assert rot.main([str(log)]) == 0
    assert log.read_bytes() == b"short\n"
    assert not (logdir / "w.log.1.gz").exists()


def test_under_cap_still_counts_down_old_rotated_files(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "100")
    monkeypatch.setenv("WATCHWIRE_LOG_KEEP", "2")
    log = logdir / "w.log"
    log.write_bytes(b"short\n")
    for n in range(1, 5):
        write_gz(logdir / f"w.log.{n}.gz", b"x")
    assert rot.main([str(log)]) == 0
    assert listing(logdir) == ["w.log", "w.log.1.gz", "w.log.2.gz"]


def test_at_cap_rotates_and_truncates(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "10")
    log = logdir / "w.log"
    payload = b"0123456789ABCDEF\n"
    log.write_bytes(payload)
    assert rot.main([str(log)]) == 0
    assert log.stat().st_size == 0
    with gzip.open(logdir / "w.log.1.gz", "rb") as fh:
        assert fh.read() == payload
    err = capsys.readouterr().err
    assert f"rotated w.log.1.gz bytes={len(payload)}" in err
    assert payload.decode() not in err


def test_a_log_of_exactly_the_cap_is_rotated_and_one_byte_under_is_not(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "10")
    log = logdir / "w.log"
    log.write_bytes(b"123456789")
    assert rot.main([str(log)]) == 0
    assert log.stat().st_size == 9 and not (logdir / "w.log.1.gz").exists()
    log.write_bytes(b"1234567890")
    assert rot.main([str(log)]) == 0
    assert log.stat().st_size == 0 and (logdir / "w.log.1.gz").exists()


def test_shifts_existing_rotated_files_up_by_one(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"new\n")
    write_gz(logdir / "w.log.1.gz", b"one")
    write_gz(logdir / "w.log.2.gz", b"two")
    rot.main([str(log)])
    for n, want in ((1, b"new\n"), (2, b"one"), (3, b"two")):
        with gzip.open(logdir / f"w.log.{n}.gz", "rb") as fh:
            assert fh.read() == want


def test_a_rotated_file_numbered_above_keep_is_deleted(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    monkeypatch.setenv("WATCHWIRE_LOG_KEEP", "2")
    log = logdir / "w.log"
    log.write_bytes(b"new\n")
    for n in (1, 2):
        write_gz(logdir / f"w.log.{n}.gz", b"x")
    rot.main([str(log)])
    assert listing(logdir) == ["w.log", "w.log.1.gz", "w.log.2.gz"]
    assert "removed w.log.3.gz reason=count" in capsys.readouterr().err


def test_a_rotated_file_older_than_max_days_is_deleted_whatever_its_number(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "100")
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_DAYS", "14")
    old = time.time() - 15 * DAY
    write_gz(logdir / "w.log.1.gz", b"stale", mtime=old)
    write_gz(logdir / "w.log.2.gz", b"fresh", mtime=time.time())
    (logdir / "w.log").write_bytes(b"small\n")
    rot.main([str(logdir / "w.log")])
    assert listing(logdir) == ["w.log", "w.log.2.gz"]
    assert "removed w.log.1.gz reason=age" in capsys.readouterr().err


def test_copy_failure_leaves_the_log_untruncated_no_temp_and_exit_1(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    payload = b"precious bytes\n"
    log.write_bytes(payload)

    def full_disk(self, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(gzip.GzipFile, "write", full_disk)
    assert rot.main([str(log)]) == 1
    assert log.read_bytes() == payload
    assert listing(logdir) == ["w.log"]
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "not rotated" in err[0]


def test_the_live_log_keeps_its_inode_and_an_append_handle_writes_at_the_start(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"before\n")
    os.chmod(log, 0o640)
    inode = log.stat().st_ino
    with open(log, "ab") as writer:
        writer.write(b"more\n")
        writer.flush()  # the service writes through the kernel; flush so the copy sees the line
        rot.main([str(log)])
        writer.write(b"after\n")
    assert log.stat().st_ino == inode
    assert stat.S_IMODE(log.stat().st_mode) == 0o640
    assert log.read_bytes() == b"after\n"


def test_no_byte_present_at_read_is_lost(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    payload = bytes(range(256)) * 4100  # about 1.05 MiB: crosses the 1 MiB chunk boundary
    log.write_bytes(payload)
    rot.main([str(log)])
    with gzip.open(logdir / "w.log.1.gz", "rb") as fh:
        assert fh.read() == payload


def test_only_exact_rotated_names_in_the_log_directory_are_touched(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    monkeypatch.setenv("WATCHWIRE_LOG_KEEP", "1")
    log = logdir / "w.log"
    log.write_bytes(b"new\n")
    others = {
        "w.log.bak": b"backup",
        "w.log.1.gz.keep": b"keep",
        "w.logX.2.gz": b"other log",
        "other.3.gz": b"other",
    }
    for name, data in others.items():
        (logdir / name).write_bytes(data)
    write_gz(logdir / "w.log.1.gz", b"one")
    write_gz(logdir / "w.log.2.gz", b"two")
    rot.main([str(log)])
    for name, data in others.items():
        assert (logdir / name).read_bytes() == data
    assert listing(logdir) == sorted(list(others) + ["w.log", "w.log.1.gz"])


def test_rotated_files_are_mode_0600(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"new\n")
    rot.main([str(log)])
    assert stat.S_IMODE((logdir / "w.log.1.gz").stat().st_mode) == 0o600


def test_stderr_has_one_line_per_action_and_no_log_content(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    monkeypatch.setenv("WATCHWIRE_LOG_KEEP", "1")
    log = logdir / "w.log"
    log.write_bytes(b"SECRET-LINE-CONTENT\n")
    write_gz(logdir / "w.log.1.gz", b"x")
    rot.main([str(log)])
    lines = capsys.readouterr().err.strip().splitlines()
    assert lines[0] == "rotated w.log.1.gz bytes=20"
    assert lines[1] == "removed w.log.2.gz reason=count"
    assert all(re.match(r"^(rotated|removed) ", line) for line in lines)
    assert "SECRET" not in "\n".join(lines)


def test_a_read_across_several_chunks_round_trips(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    payload = os.urandom(rot.CHUNK * 2 + 123)
    log.write_bytes(payload)
    rot.main([str(log)])
    with gzip.open(logdir / "w.log.1.gz", "rb") as fh:
        assert fh.read() == payload


def test_cli_under_python_I_exit_codes(logdir):
    log = logdir / "w.log"
    log.write_bytes(b"x" * 20)
    assert run_cli().returncode == 2
    done = run_cli(str(log), env={"WATCHWIRE_LOG_MAX_BYTES": "10"})
    assert done.returncode == 0, done.stderr
    assert (logdir / "w.log.1.gz").exists()
    assert log.stat().st_size == 0
    done = run_cli(str(log), env={"WATCHWIRE_LOG_KEEP": "zero"})
    assert done.returncode == 0
    assert done.stderr.startswith("WARNING WATCHWIRE_LOG_KEEP='zero'")


def test_the_documented_numbers_equal_the_script_constants(rot):
    def documented(path, setting):
        with open(os.path.join(APP_DIR, path), encoding="utf-8") as fh:
            rows = [line for line in fh if f"`{setting}`" in line and line.startswith("|")]
        assert rows, f"{setting} has no table row in {path}"
        return rows[0]

    expect = {
        "WATCHWIRE_LOG_MAX_BYTES": (str(rot.DEFAULT_MAX_BYTES), "10 MiB"),
        "WATCHWIRE_LOG_KEEP": (str(rot.DEFAULT_KEEP), None),
        "WATCHWIRE_LOG_MAX_DAYS": (str(rot.DEFAULT_MAX_DAYS), "14 days"),
    }
    for setting, (number, prose) in expect.items():
        row = documented("docs/reference.md", setting)
        assert f"`{number}`" in row or (prose and prose in row), row


def test_a_log_another_run_holds_is_left_alone(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"held\n")
    write_gz(logdir / "w.log.9.gz", b"old", mtime=1)
    (logdir / "w.log.abcdefgh.tmp").write_bytes(b"the other run's copy, still being written")
    other = os.open(rot.lock_path(str(log)), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert rot.main([str(log)]) == 0
    finally:
        os.close(other)
    assert log.read_bytes() == b"held\n"
    assert listing(logdir) == ["w.log", "w.log.9.gz", "w.log.abcdefgh.tmp"], \
        "a run that is locked out deletes nothing, least of all the live run's copy"
    assert capsys.readouterr().err.strip() == "skipped w.log reason=another run holds it"


def test_a_log_another_run_holds_with_a_shared_lock_is_left_alone_too(rot, logdir, monkeypatch, capsys):
    # The run must ask for the lock alone. A run that asked to share it would get in beside this holder.
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"held\n")
    other = os.open(rot.lock_path(str(log)), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(other, fcntl.LOCK_SH)
        assert rot.main([str(log)]) == 0
    finally:
        os.close(other)
    assert log.read_bytes() == b"held\n"
    assert listing(logdir) == ["w.log"]
    assert capsys.readouterr().err.strip() == "skipped w.log reason=another run holds it"


def test_two_logs_in_one_directory_do_not_lock_each_other_out(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    server, pusher = logdir / "server.log", logdir / "pusher.log"
    server.write_bytes(b"s\n")
    pusher.write_bytes(b"p\n")
    other = os.open(rot.lock_path(str(server)), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert rot.main([str(pusher)]) == 0
    finally:
        os.close(other)
    assert pusher.read_bytes() == b"" and gzip.decompress((logdir / "pusher.log.1.gz").read_bytes()) == b"p\n"
    assert server.read_bytes() == b"s\n"


def test_the_lock_file_is_private_never_a_followed_symlink_and_never_cleaned_as_a_copy(rot, logdir):
    log = logdir / "w.log"
    log.write_bytes(b"x\n")
    assert rot.main([str(log)]) == 0
    lock = logdir / "w.log.rotate.lock"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert rot.main([str(log)]) == 0 and lock.exists(), "a second run keeps the lock file"
    lock.unlink()
    elsewhere = logdir / "elsewhere"
    elsewhere.write_bytes(b"untouched")
    lock.symlink_to(elsewhere)
    assert rot.main([str(log)]) == 1
    assert elsewhere.read_bytes() == b"untouched"


def test_a_log_whose_lock_cannot_be_taken_fails_alone_and_the_next_path_still_runs(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    closed, good = logdir / "closed", logdir / "good"
    closed.mkdir()
    good.mkdir()
    (closed / "w.log").write_bytes(b"c\n")
    (good / "w.log").write_bytes(b"g\n")
    closed.chmod(0o500)  # readable and searchable, so the log is seen, but no lock file can be made
    try:
        status = rot.main([str(closed / "w.log"), str(good / "w.log")])
    finally:
        closed.chmod(0o700)
    assert status == 1
    assert "rotate_log: w.log not locked: Permission denied" in capsys.readouterr().err
    assert (good / "w.log").read_bytes() == b"" and (good / "w.log.1.gz").exists()
    assert (closed / "w.log").read_bytes() == b"c\n"


def test_a_lock_error_that_is_not_busy_closes_its_descriptor(rot, logdir, monkeypatch):
    log = logdir / "w.log"
    log.write_bytes(b"x\n")
    closed = []
    real_close = os.close

    def broken(fd, how):
        raise OSError(9, "Bad file descriptor")

    monkeypatch.setattr(rot.fcntl, "flock", broken)
    monkeypatch.setattr(rot.os, "close", lambda fd: (closed.append(fd), real_close(fd))[1])
    assert rot.main([str(log)]) == 1
    assert len(closed) == 1


def test_a_log_that_cannot_be_inspected_is_refused_exit_2_never_silent(rot, logdir, capsys):
    shut = logdir / "shut"
    (shut / "inner").mkdir(parents=True)
    (shut / "inner" / "w.log").write_bytes(b"x\n")
    shut.chmod(0o600)  # no search bit: nothing under it can be looked at
    try:
        status = rot.main([str(shut / "inner" / "w.log")])
    finally:
        shut.chmod(0o700)
    assert status == 2
    assert "cannot be inspected: Permission denied" in capsys.readouterr().err


def test_a_symlink_put_in_place_after_the_check_is_not_followed(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    target = logdir / "elsewhere.txt"
    target.write_bytes(b"not a log\n")
    log = logdir / "w.log"
    log.symlink_to(target)
    monkeypatch.setattr(rot, "check_path", lambda path: os.stat(path))  # the check saw a plain file
    assert rot.main([str(log)]) == 1
    assert target.read_bytes() == b"not a log\n"
    assert listing(logdir) == ["elsewhere.txt", "w.log"]


def test_a_log_rotated_by_another_run_since_its_size_was_read_is_not_rotated_again(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "100")
    log = logdir / "w.log"
    log.write_bytes(b"small\n")
    real = os.lstat(log)

    class Stale:
        st_mode, st_size = real.st_mode, 5000

    monkeypatch.setattr(rot, "check_path", lambda path: Stale)
    assert rot.main([str(log)]) == 0
    assert log.read_bytes() == b"small\n"
    assert listing(logdir) == ["w.log"]


def test_a_failed_rotation_still_deletes_old_rotated_files(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"precious bytes\n")
    write_gz(logdir / "w.log.1.gz", b"old", mtime=1)
    seen = []

    def full_disk(self, data):
        seen.append(listing(logdir))
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(gzip.GzipFile, "write", full_disk)
    assert rot.main([str(log)]) == 1
    assert len(seen) == 1 and "w.log.1.gz" not in seen[0], "the old file is deleted before the copy is tried: %r" % seen
    assert listing(logdir) == ["w.log"]
    assert log.read_bytes() == b"precious bytes\n"


def test_a_missing_log_still_has_its_old_rotated_files_deleted(rot, logdir):
    write_gz(logdir / "w.log.1.gz", b"old", mtime=1)
    write_gz(logdir / "w.log.2.gz", b"young")
    assert rot.main([str(logdir / "w.log")]) == 0
    assert listing(logdir) == ["w.log.2.gz"]


def test_a_log_in_a_directory_that_does_not_exist_is_nothing_done(rot, logdir):
    assert rot.main([str(logdir / "gone" / "w.log")]) == 0


def test_the_copy_a_stopped_run_left_is_removed_and_nothing_else(rot, logdir, capsys):
    log = logdir / "w.log"
    log.write_bytes(b"x\n")
    (logdir / "w.log.zcev5d0o.tmp").write_bytes(b"half a copy")
    for keep in ("w.log.tmp", "w.log.toolongname.tmp", "w.log.zcev5d0o.tmp.keep", "other.log.zcev5d0o.tmp"):
        (logdir / keep).write_bytes(b"not ours")
    assert rot.main([str(log)]) == 0
    assert listing(logdir) == sorted(
        ["w.log", "w.log.tmp", "w.log.toolongname.tmp", "w.log.zcev5d0o.tmp.keep", "other.log.zcev5d0o.tmp"])
    assert capsys.readouterr().err.strip() == "removed w.log.zcev5d0o.tmp reason=left by a stopped run"


def test_a_temp_name_made_by_the_script_matches_what_it_cleans(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"x\n")
    seen = []
    real = rot.shift_rotated
    monkeypatch.setattr(rot, "shift_rotated", lambda path: (seen.extend(rot.stale_temps(path)), real(path)))
    assert rot.main([str(log)]) == 0
    assert len(seen) == 1, "the copy in progress has the name the cleanup looks for"


def test_a_very_long_number_takes_the_default_with_a_warning(rot, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "9" * 5000)
    assert rot.setting("WATCHWIRE_LOG_MAX_BYTES", rot.DEFAULT_MAX_BYTES) == rot.DEFAULT_MAX_BYTES
    assert capsys.readouterr().err.startswith("WARNING WATCHWIRE_LOG_MAX_BYTES=")
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "9" * 18)
    assert rot.setting("WATCHWIRE_LOG_MAX_BYTES", rot.DEFAULT_MAX_BYTES) == int("9" * 18)


def test_a_refused_path_does_not_stop_the_other_paths(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    out = logdir / "out.log"
    out.write_bytes(b"rotate me\n")
    target = logdir / "target.txt"
    target.write_bytes(b"not a log\n")
    (logdir / "err.log").symlink_to(target)
    assert rot.main([str(logdir / "err.log"), str(out)]) == 2
    assert out.stat().st_size == 0 and (logdir / "out.log.1.gz").exists()
    assert target.read_bytes() == b"not a log\n"


def test_the_copy_is_on_disk_before_the_log_is_truncated(rot, logdir, monkeypatch):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"x\n")
    order = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        order.append("fsync %s log=%d" % (kind, log.stat().st_size))
        return real_fsync(fd)

    def replace(src, dst):
        order.append("rename")
        return real_replace(src, dst)

    monkeypatch.setattr(rot.os, "fsync", fsync)
    monkeypatch.setattr(rot.os, "replace", replace)
    assert rot.main([str(log)]) == 0
    assert order == ["fsync file log=2", "rename", "fsync directory log=2"], order
    assert log.read_bytes() == b""


def test_a_directory_that_will_not_sync_is_warned_about_and_the_log_is_still_truncated(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"x\n")

    def no_sync(directory):
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(rot, "sync_directory", no_sync)
    assert rot.main([str(log)]) == 0
    assert log.read_bytes() == b"" and gzip.decompress((logdir / "w.log.1.gz").read_bytes()) == b"x\n"
    assert "WARNING w.log directory not synced: Invalid argument; truncating anyway" in capsys.readouterr().err


def test_a_stopped_copy_beside_a_missing_log_is_removed(rot, logdir, capsys):
    (logdir / "w.log.abcdefgh.tmp").write_bytes(b"half a copy")
    assert rot.main([str(logdir / "w.log")]) == 0
    assert listing(logdir) == []


def test_a_directory_that_cannot_be_listed_is_refused_and_the_next_path_still_runs(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    dark, good = logdir / "dark", logdir / "good"
    dark.mkdir()
    good.mkdir()
    (good / "w.log").write_bytes(b"g\n")
    dark.chmod(0o311)  # searchable, so the absent log is seen as absent, but its directory cannot be listed
    try:
        status = rot.main([str(dark / "w.log"), str(good / "w.log")])
    finally:
        dark.chmod(0o700)
    assert status == 2
    assert "cannot be inspected: Permission denied" in capsys.readouterr().err
    assert (good / "w.log").read_bytes() == b"" and (good / "w.log.1.gz").exists()


def test_a_lock_file_that_cannot_be_made_still_gets_old_files_deleted(rot, logdir, monkeypatch, capsys):
    log = logdir / "w.log"
    log.write_bytes(b"x\n")
    write_gz(logdir / "w.log.9.gz", b"old")
    write_gz(logdir / "w.log.1.gz", b"recent")

    def full_disk(path):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(rot, "hold", full_disk)
    assert rot.main([str(log)]) == 1
    assert listing(logdir) == ["w.log", "w.log.1.gz"]
    err = capsys.readouterr().err
    assert "rotate_log: w.log not locked: No space left on device; deleting old rotated files without the lock" in err
    assert "removed w.log.9.gz reason=count" in err


def test_a_rotated_file_that_vanishes_during_the_delete_pass_is_passed_over(rot, logdir, monkeypatch):
    log = logdir / "w.log"
    write_gz(logdir / "w.log.9.gz", b"old")
    real = rot.rotated_files
    monkeypatch.setattr(rot, "rotated_files", lambda path: real(path) + [(8, str(logdir / "w.log.8.gz"))])
    rot.prune(str(log), 5, 14, time.time())
    assert listing(logdir) == []


def test_the_script_header_describes_the_lock_it_takes(rot):
    text = " ".join(rot.__doc__.split())
    assert "<log>.rotate.lock" in text and "another run holds this log" in text
    assert "lock on the log's directory" not in text and "holds the directory" not in text
    assert "never under sudo" in text and '"not locked: Permission denied"' in text
    assert "Deleting the lock file recovers it" in text


def test_a_rotated_file_deleted_between_the_look_and_the_delete_does_not_stop_the_pass(rot, logdir, monkeypatch, capsys):
    log = logdir / "w.log"
    for number in (6, 7, 8):
        write_gz(logdir / ("w.log.%d.gz" % number), b"old")
    real_unlink = os.unlink

    def racing_unlink(path):
        if str(path).endswith("w.log.6.gz"):
            real_unlink(path)  # the other run gets there first
        real_unlink(path)

    monkeypatch.setattr(rot.os, "unlink", racing_unlink)
    rot.prune(str(log), 5, 14, time.time())
    assert listing(logdir) == []
    assert "removed w.log.6.gz" not in capsys.readouterr().err, "a file this run did not delete is not reported"


def test_a_lock_file_that_exists_but_cannot_be_opened_deletes_nothing(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"x\n")
    write_gz(logdir / "w.log.9.gz", b"old", mtime=1)
    lock = logdir / "w.log.rotate.lock"
    lock.write_bytes(b"")
    lock.chmod(0o000)  # stands in for a lock file another user owns, which a run may be holding
    try:
        status = rot.main([str(log)])
    finally:
        lock.chmod(0o600)
    assert status == 1
    assert listing(logdir) == ["w.log", "w.log.9.gz"] and log.read_bytes() == b"x\n"
    assert capsys.readouterr().err.strip() == "rotate_log: w.log not locked: Permission denied; nothing deleted, see the lock file's owner"


def test_the_delete_pass_without_the_lock_keeps_the_age_rule(rot, logdir, monkeypatch, capsys):
    log = logdir / "w.log"
    log.write_bytes(b"x\n")
    write_gz(logdir / "w.log.1.gz", b"old", mtime=time.time() - 20 * DAY)
    write_gz(logdir / "w.log.2.gz", b"recent")

    def full_disk(path):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(rot, "hold", full_disk)
    assert rot.main([str(log)]) == 1
    assert listing(logdir) == ["w.log", "w.log.2.gz"]
    assert "removed w.log.1.gz reason=age" in capsys.readouterr().err


def test_a_delete_pass_without_the_lock_that_fails_does_not_stop_the_next_path(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    first, second = logdir / "a.log", logdir / "b.log"
    first.write_bytes(b"a\n")
    second.write_bytes(b"b\n")
    write_gz(logdir / "a.log.9.gz", b"old")
    real_hold, real_unlink = rot.hold, os.unlink

    def hold(path):
        if path.endswith("a.log"):
            raise OSError(28, "No space left on device")
        return real_hold(path)

    def unlink(path):
        if str(path).endswith("a.log.9.gz"):
            raise OSError(30, "Read-only file system")
        return real_unlink(path)

    monkeypatch.setattr(rot, "hold", hold)
    monkeypatch.setattr(rot.os, "unlink", unlink)
    assert rot.main([str(first), str(second)]) == 1
    assert "rotate_log: a.log not pruned: [Errno 30] Read-only file system" in capsys.readouterr().err
    assert second.read_bytes() == b"" and (logdir / "b.log.1.gz").exists()


def test_a_dangling_symlink_at_the_lock_path_deletes_nothing(rot, logdir, monkeypatch, capsys):
    monkeypatch.setenv("WATCHWIRE_LOG_MAX_BYTES", "1")
    log = logdir / "w.log"
    log.write_bytes(b"x\n")
    write_gz(logdir / "w.log.9.gz", b"old", mtime=1)
    (logdir / "w.log.rotate.lock").symlink_to(logdir / "nowhere")
    assert rot.main([str(log)]) == 1
    assert sorted(os.listdir(logdir)) == ["w.log", "w.log.9.gz", "w.log.rotate.lock"]
    assert log.read_bytes() == b"x\n" and not (logdir / "nowhere").exists()
    assert "nothing deleted, see the lock file's owner" in capsys.readouterr().err
