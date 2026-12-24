"""Rotate watchwire log files in place: gzip a copy to <log>.1.gz, then truncate the live log.

    python rotate_log.py <log-file> [<log-file> ...]

Settings come from the environment. A value that is not a whole number of at least 1 is replaced by its
default, with one WARNING line on stderr, and the run goes on:
  WATCHWIRE_LOG_MAX_BYTES  a log at or over this size is rotated (default 10485760, 10 MiB)
  WATCHWIRE_LOG_KEEP       rotated files kept per log (default 5)
  WATCHWIRE_LOG_MAX_DAYS   a rotated file older than this many days is deleted (default 14)

The live log keeps its inode and mode. It is read in 1 MiB chunks, copied, and only then truncated to
length 0 through the same handle, so a service that holds it open in append mode writes its next line
at the start of the empty file. Lines written between the read and the truncate are lost: the window is
one copy of the file.

Two runs at once never rotate one log twice: the second finds the log locked and leaves it.

Exit codes: 0 done (or the log does not exist, or another run holds it), 1 a copy or rename failed,
2 refused (symlink, not a regular file, no arguments). Standard library only.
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
    if re.fullmatch(r"[0-9]+", raw) and int(raw) >= 1:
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


def compress_to_temp(fh, log):
    """Gzip the log's bytes, read from fh in chunks, into a temp file beside the log. Returns (temp, bytes)."""
    directory, base = os.path.split(log)
    fd, temp = tempfile.mkstemp(dir=directory, prefix=base + ".", suffix=".tmp")
    total = 0
    try:
        with os.fdopen(fd, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb") as gz:
            while chunk := fh.read(CHUNK):
                gz.write(chunk)
                total += len(chunk)
    except Exception:
        os.unlink(temp)
        raise
    return temp, total


def shift_rotated(log):
    """Move <log>.N.gz to <log>.N+1.gz, highest N first, so no name is overwritten."""
    for number, path in reversed(rotated_files(log)):
        os.replace(path, rotated_path(log, number + 1))


def rotate_copy(log, max_bytes):
    """Copy the log to <log>.1.gz and truncate it. Returns the bytes copied. The truncate comes last."""
    # O_NOFOLLOW: a symlink put in place after the check is refused here, never followed.
    with os.fdopen(os.open(log, os.O_RDWR | os.O_NOFOLLOW), "r+b") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise Refused(f"{log} is not a regular file")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held until the handle closes
        except BlockingIOError:
            say(f"skipped {os.path.basename(log)} reason=another run holds it")
            return 0
        if os.fstat(fh.fileno()).st_size < max_bytes:  # another run rotated it since the size was read
            return 0
        temp, size = compress_to_temp(fh, log)
        try:
            shift_rotated(log)
            os.replace(temp, rotated_path(log, 1))
        except Exception:
            if os.path.exists(temp):
                os.unlink(temp)
            raise
        fh.truncate(0)
    say(f"rotated {os.path.basename(rotated_path(log, 1))} bytes={size}")
    return size


def prune(log, keep, max_days, now):
    """Delete rotated files numbered above keep, and any whose mtime is older than max_days."""
    for number, path in rotated_files(log):
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            continue
        if number > keep:
            reason = "count"
        elif now - st.st_mtime > max_days * 86400:
            reason = "age"
        else:
            continue
        os.unlink(path)
        say(f"removed {os.path.basename(path)} reason={reason}")


def main(argv):
    if not argv:
        say("usage: rotate_log.py <log-file> [<log-file> ...]")
        return REFUSED
    try:
        max_bytes = setting("WATCHWIRE_LOG_MAX_BYTES", DEFAULT_MAX_BYTES)
        keep = setting("WATCHWIRE_LOG_KEEP", DEFAULT_KEEP)
        max_days = setting("WATCHWIRE_LOG_MAX_DAYS", DEFAULT_MAX_DAYS)
        logs = [(os.path.abspath(path), check_path(os.path.abspath(path))) for path in argv]
    except Refused as exc:
        say(f"rotate_log: refused: {exc}")
        return REFUSED
    status = 0
    now = time.time()
    for log, st in logs:
        if st is None:
            continue
        try:
            if st.st_size >= max_bytes:
                rotate_copy(log, max_bytes)
            prune(log, keep, max_days, now)
        except Exception as exc:
            say(f"rotate_log: {os.path.basename(log)} not rotated: {exc}")
            status = FAILED
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
