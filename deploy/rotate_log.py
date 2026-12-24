"""Rotate watchwire log files in place: gzip a copy to <log>.1.gz, then truncate the live log.

    python rotate_log.py <log-file> [<log-file> ...]

Settings come from the environment. A value that is not a whole number of at least 1 is replaced by its
default, with one WARNING line on stderr, and the run goes on:
  WATCHWIRE_LOG_MAX_BYTES  a log at or over this size is rotated (default 10485760, 10 MiB)
  WATCHWIRE_LOG_KEEP       rotated files kept per log (default 5)
  WATCHWIRE_LOG_MAX_DAYS   a rotated file older than this many days is deleted (default 14)

The live log keeps its inode and mode. It is read in 1 MiB chunks, copied, and only then truncated to
length 0 through the same handle, so a service that holds it open in append mode writes its next line
at the start of the empty file. Lines written between the last read and the truncate are lost. That window is
the time to compress and sync the copy, so a busy service loses some lines at each rotation and never
writes one twice.

10 MiB is the size at which a run rotates, checked each time the script runs. It is not a hard limit:
between runs the live log grows as fast as the service writes, and a rotated file holds all of it.

Every run, for each log, under that log's own lock, the file <log>.rotate.lock beside it: it removes the
copy a stopped run left behind, deletes rotated files that are too many or too old, rotates when the log
is at or over the size, and deletes again. Each of those steps is tried even when another failed, so a
full disk still gets its old files deleted, and so does a log that no longer exists. Two runs at once
never work on one log together: the second leaves it alone. Two logs in one directory never wait on each
other. The lock file is left in place, mode 0600, owned by whoever ran first. Run the script as the user who
owns the log, never under sudo: a lock file the log's owner cannot open stops every later run with
"not locked: Permission denied" and exit 1, and that run deletes nothing, since the lock may be held.
Deleting the lock file recovers it, once no run is using it. When no lock file exists and none can be made, as on a full disk,
the run still deletes old rotated files, without the lock, says so and exits 1.

Exit codes: 0 done (or another run holds this log), 1 a step failed, 2 a path was refused (symlink, not
a regular file, cannot be inspected) or no path was given. A refused path never stops the other paths.
Standard library only.
"""

import fcntl
import gzip
import os
import re
import stat
import sys
import tempfile
import time

DEFAULT_MAX_BYTES = 10485760
DEFAULT_KEEP = 5
DEFAULT_MAX_DAYS = 14
CHUNK = 1024 * 1024
FAILED = 1
REFUSED = 2


class Refused(Exception):
    """A setting or a path the script will not touch."""


def say(line):
    print(line, file=sys.stderr)


def setting(name, default):
    """The value of a setting. A value that is not a whole number of 1 or more is replaced by the default, with one WARNING line."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    if re.fullmatch(r"[0-9]{1,18}", raw) and int(raw) >= 1:  # 18 digits: int() refuses a very long number
        return int(raw)
    say(f"WARNING {name}={raw[:40]!r} is not a whole number of 1 or more; using the default {default}")
    return default


def check_path(log):
    """The log's lstat, or None when it does not exist. A symlink or other non-file is refused."""
    try:
        st = os.lstat(log)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Refused(f"{log} cannot be inspected: {exc.strerror}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise Refused(f"{log} is not a regular file (symlink or other); nothing touched")
    return st


def rotated_path(log, number):
    return f"{log}.{number}.gz"


def rotated_files(log):
    """(number, path) for each file named exactly <log>.<digits>.gz in the log's own directory, ascending."""
    directory, base = os.path.split(log)
    pattern = re.compile(re.escape(base) + r"\.([1-9][0-9]*)\.gz\Z")
    found = []
    for name in os.listdir(directory):
        match = pattern.match(name)
        if match:
            found.append((int(match.group(1)), os.path.join(directory, name)))
    return sorted(found)


def stale_temps(log):
    """Paths named <log>.<8 characters>.tmp beside the log: the copy of a run that was stopped mid-way."""
    directory, base = os.path.split(log)
    pattern = re.compile(re.escape(base) + r"\.[a-z0-9_]{8}\.tmp\Z")
    return [os.path.join(directory, name) for name in sorted(os.listdir(directory)) if pattern.match(name)]


def clear_temps(log):
    """Delete what a stopped run left. Called under the lock, so no live run owns any of them."""
    for path in stale_temps(log):
        os.unlink(path)
        say(f"removed {os.path.basename(path)} reason=left by a stopped run")


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def compress_to_temp(fh, log):
    """Gzip the log's bytes, read from fh in chunks, into a temp file beside the log, on disk. Returns (temp, bytes)."""
    directory, base = os.path.split(log)
    fd, temp = tempfile.mkstemp(dir=directory, prefix=base + ".", suffix=".tmp")
    total = 0
    try:
        with os.fdopen(fd, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb") as gz:
                while chunk := fh.read(CHUNK):
                    gz.write(chunk)
                    total += len(chunk)
            raw.flush()
            os.fsync(raw.fileno())
    except Exception:
        os.unlink(temp)
        raise
    return temp, total


def shift_rotated(log):
    """Move <log>.N.gz to <log>.N+1.gz, highest N first, so no name is overwritten."""
    for number, path in reversed(rotated_files(log)):
        os.replace(path, rotated_path(log, number + 1))


def rotate_copy(log, max_bytes):
    """Copy the log to <log>.1.gz and truncate it. The copy is on disk before the truncate, which comes last."""
    # O_NOFOLLOW: a symlink put in place after the check is refused here, never followed.
    with os.fdopen(os.open(log, os.O_RDWR | os.O_NOFOLLOW), "r+b") as fh:
        opened = os.fstat(fh.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise Refused(f"{log} is not a regular file")
        if opened.st_size < max_bytes:  # it shrank since its size was read
            return
        temp, size = compress_to_temp(fh, log)
        try:
            shift_rotated(log)
            os.replace(temp, rotated_path(log, 1))
        except Exception:
            if os.path.exists(temp):
                os.unlink(temp)
            raise
        try:
            sync_directory(os.path.dirname(log))
        except OSError as exc:
            # The copy's bytes are on disk, but its new name may not survive a power loss right now. That small
            # risk is taken: leaving the log whole here would copy it again on every run, for ever.
            say(f"WARNING {os.path.basename(log)} directory not synced: {exc.strerror}; truncating anyway")
        fh.truncate(0)
    say(f"rotated {os.path.basename(rotated_path(log, 1))} bytes={size}")


def prune(log, keep, max_days, now):
    """Delete rotated files numbered above keep, and any whose mtime is older than max_days."""
    for number, path in rotated_files(log):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue  # another run moved or deleted it
        if not stat.S_ISREG(st.st_mode):
            continue
        if number > keep:
            reason = "count"
        elif now - st.st_mtime > max_days * 86400:
            reason = "age"
        else:
            continue
        try:
            os.unlink(path)
        except FileNotFoundError:
            continue  # another run deleted it between the look and the delete
        say(f"removed {os.path.basename(path)} reason={reason}")


def lock_path(log):
    return log + ".rotate.lock"


def hold(log):
    """This log's lock as an open descriptor, or None when another run holds it. The lock file stays in place."""
    fd = os.open(lock_path(log), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def tend(log, max_bytes, keep, max_days, now):
    """Everything one run does for one log. Returns its exit status."""
    directory, base = os.path.split(log)
    try:
        os.stat(directory)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        say(f"rotate_log: refused: {log} cannot be inspected: {exc.strerror}")
        return REFUSED
    try:
        st = check_path(log)
        if st is None and not rotated_files(log) and not stale_temps(log):
            return 0  # no log and nothing left of one: no lock file is made for it
    except Refused as exc:
        say(f"rotate_log: refused: {exc}")
        return REFUSED
    except OSError as exc:
        say(f"rotate_log: refused: {log} cannot be inspected: {exc.strerror}")
        return REFUSED
    try:
        lock = hold(log)
    except OSError as exc:
        if os.path.lexists(lock_path(log)):
            # A lock file that is there but cannot be opened may be held by a run that is rotating right now,
            # and that run reuses the names a delete pass would remove. So nothing is deleted.
            say(f"rotate_log: {base} not locked: {exc.strerror}; nothing deleted, see the lock file's owner")
            return FAILED
        # No lock file exists and none can be made, as on a full disk. No run can hold a lock that is not
        # there, and deleting old files frees space.
        say(f"rotate_log: {base} not locked: {exc.strerror}; deleting old rotated files without the lock")
        try:
            prune(log, keep, max_days, now)
        except Exception as inner:
            say(f"rotate_log: {base} not pruned: {inner}")
        return FAILED
    if lock is None:
        say(f"skipped {base} reason=another run holds it")
        return 0
    failed = []

    def attempt(what, step):
        try:
            step()
        except Exception as exc:
            say(f"rotate_log: {base} not {what}: {exc}")
            failed.append(what)

    try:
        attempt("cleaned", lambda: clear_temps(log))
        attempt("pruned", lambda: prune(log, keep, max_days, now))
        if st is not None and st.st_size >= max_bytes:
            attempt("rotated", lambda: rotate_copy(log, max_bytes))
            attempt("pruned", lambda: prune(log, keep, max_days, now))
    finally:
        os.close(lock)
    return FAILED if failed else 0


def main(argv):
    if not argv:
        say("usage: rotate_log.py <log-file> [<log-file> ...]")
        return REFUSED
    max_bytes = setting("WATCHWIRE_LOG_MAX_BYTES", DEFAULT_MAX_BYTES)
    keep = setting("WATCHWIRE_LOG_KEEP", DEFAULT_KEEP)
    max_days = setting("WATCHWIRE_LOG_MAX_DAYS", DEFAULT_MAX_DAYS)
    now = time.time()
    return max(tend(os.path.abspath(path), max_bytes, keep, max_days, now) for path in argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
