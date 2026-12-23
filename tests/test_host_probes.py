import importlib.util
import json
import random
import re
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent
SCRIPT = APP / "pusher" / "probes" / "host_probes.py"

spec = importlib.util.spec_from_file_location("host_probes", SCRIPT)
hp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hp)

class FakeRun:
    """Returns queued replies in order. A reply is (returncode, stdout) or an exception to raise."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        code, out = reply
        return subprocess.CompletedProcess(argv, code, out, "")


def uptime_file(tmp_path, text="1000.00 500.00\n"):
    path = tmp_path / "uptime"
    path.write_text(text)
    return str(path)


def assert_argv_contract(fake):
    for argv, kwargs in fake.calls:
        assert isinstance(argv, list)
        assert kwargs["timeout"] == 8
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True


# uptime-over

def test_uptime_over_healthy(tmp_path, capsys):
    assert hp.main(["uptime-over", "900"], uptime_path=uptime_file(tmp_path)) == 0


def test_uptime_over_unhealthy(tmp_path):
    path = uptime_file(tmp_path, "100.0 50.0\n")
    assert hp.main(["uptime-over", "900"], uptime_path=path) == 1


def test_uptime_over_failed_read_missing_file(tmp_path):
    assert hp.main(["uptime-over", "900"], uptime_path=str(tmp_path / "nope")) == 2


def test_uptime_over_exactly_equal_is_unhealthy(tmp_path):
    path = uptime_file(tmp_path, "900.0 10.0\n")
    assert hp.main(["uptime-over", "900"], uptime_path=path) == 1


def test_uptime_over_just_above_is_healthy(tmp_path):
    path = uptime_file(tmp_path, "900.5 10.0\n")
    assert hp.main(["uptime-over", "900"], uptime_path=path) == 0


def test_uptime_over_unparseable_file_is_failed_read(tmp_path):
    path = uptime_file(tmp_path, "garbage\n")
    assert hp.main(["uptime-over", "900"], uptime_path=path) == 2


def test_uptime_over_bad_seconds_is_usage_error(tmp_path):
    assert hp.main(["uptime-over", "abc"], uptime_path=uptime_file(tmp_path)) == 2
    assert hp.main(["uptime-over", "-5"], uptime_path=uptime_file(tmp_path)) == 2


# last-boot-clean

def test_last_boot_clean_healthy():
    fake = FakeRun((0, "Reached target Shutdown.\n"))
    assert hp.main(["last-boot-clean"], run=fake) == 0
    assert fake.calls[0][0] == ["journalctl", "-b", "-1", "-n", "80", "--no-pager", "-o", "cat"]
    assert_argv_contract(fake)


def test_last_boot_clean_accepts_final_target_line():
    assert hp.main(["last-boot-clean"], run=FakeRun((0, "Reached target Final Step.\n"))) == 0


def test_last_boot_clean_accepts_systemd_shutdown_line():
    assert hp.main(["last-boot-clean"], run=FakeRun((0, "systemd-shutdown[1]: Sending SIGTERM\n"))) == 0


def test_last_boot_clean_unhealthy():
    assert hp.main(["last-boot-clean"], run=FakeRun((0, "kernel panic\n"))) == 1


def test_last_boot_clean_failed_read():
    assert hp.main(["last-boot-clean"], run=FakeRun((1, ""))) == 2


# kernel-log-absent

def test_kernel_log_absent_healthy():
    fake = FakeRun((0, "usb 1-1: new device\n"))
    assert hp.main(["kernel-log-absent", "Hardware Error"], run=fake) == 0
    assert fake.calls[0][0] == ["journalctl", "-k", "-b", "--no-pager", "-o", "cat"]
    assert_argv_contract(fake)


def test_kernel_log_absent_unhealthy():
    assert hp.main(["kernel-log-absent", "Hardware Error"], run=FakeRun((0, "mce: Hardware Error\n"))) == 1


def test_kernel_log_absent_one_matching_line_among_many_is_unhealthy():
    out = "usb 1-1: new device\nmce: Hardware Error\nnet: link up\n"
    assert hp.main(["kernel-log-absent", "Hardware Error"], run=FakeRun((0, out))) == 1


def test_kernel_log_absent_empty_journal_is_failed_read():
    assert hp.main(["kernel-log-absent", "x"], run=FakeRun((0, ""))) == 2
    assert hp.main(["kernel-log-absent", "x"], run=FakeRun((0, " \n\n"))) == 2


def test_last_boot_clean_empty_journal_is_failed_read():
    assert hp.main(["last-boot-clean"], run=FakeRun((0, ""))) == 2


def test_kernel_log_absent_failed_read():
    assert hp.main(["kernel-log-absent", "x"], run=FakeRun((1, ""))) == 2


def test_kernel_log_absent_timeout_is_failed_read():
    exc = subprocess.TimeoutExpired(cmd="journalctl", timeout=8)
    assert hp.main(["kernel-log-absent", "x"], run=FakeRun(exc)) == 2


def test_kernel_log_absent_bad_regex_is_usage_error_without_running():
    fake = FakeRun()
    assert hp.main(["kernel-log-absent", "(unclosed"], run=fake) == 2
    assert fake.calls == []


# file-match-count-at-most

def test_file_match_count_healthy(tmp_path):
    path = tmp_path / "log.txt"
    path.write_text("ERROR a\nok\nERROR b\n")
    assert hp.main(["file-match-count-at-most", str(path), "ERROR", "2"]) == 0


def test_file_match_count_unhealthy(tmp_path):
    path = tmp_path / "log.txt"
    path.write_text("ERROR a\nERROR b\nERROR c\n")
    assert hp.main(["file-match-count-at-most", str(path), "ERROR", "2"]) == 1


def test_file_match_count_missing_file_is_failed_read(tmp_path):
    assert hp.main(["file-match-count-at-most", str(tmp_path / "absent"), "ERROR", "0"]) == 2


def test_file_match_count_unreadable_is_failed_read(tmp_path):
    assert hp.main(["file-match-count-at-most", str(tmp_path), "ERROR", "0"]) == 2


def test_file_match_count_bad_max_is_usage_error(tmp_path):
    path = tmp_path / "log.txt"
    path.write_text("")
    assert hp.main(["file-match-count-at-most", str(path), "ERROR", "x"]) == 2
    assert hp.main(["file-match-count-at-most", str(path), "ERROR", "-1"]) == 2


def test_file_match_count_bad_regex_is_usage_error(tmp_path):
    path = tmp_path / "log.txt"
    path.write_text("")
    assert hp.main(["file-match-count-at-most", str(path), "[", "0"]) == 2


# no-failed-units

def test_no_failed_units_healthy():
    fake = FakeRun((0, "\n"))
    assert hp.main(["no-failed-units"], run=fake) == 0
    assert fake.calls[0][0] == ["systemctl", "--failed", "--plain", "--no-legend"]
    assert_argv_contract(fake)


def test_no_failed_units_whitespace_only_lines_are_healthy():
    assert hp.main(["no-failed-units"], run=FakeRun((0, "   \n\t\n  \n"))) == 0


def test_no_failed_units_unhealthy():
    assert hp.main(["no-failed-units"], run=FakeRun((0, "foo.service loaded failed failed Foo\n"))) == 1


def test_no_failed_units_failed_read():
    assert hp.main(["no-failed-units"], run=FakeRun((1, ""))) == 2


def test_no_failed_units_oserror_is_failed_read():
    assert hp.main(["no-failed-units"], run=FakeRun(OSError("no systemctl"))) == 2


def test_no_failed_units_timeout_is_failed_read():
    exc = subprocess.TimeoutExpired(cmd="systemctl", timeout=8)
    assert hp.main(["no-failed-units"], run=FakeRun(exc)) == 2


# containers-healthy

def test_containers_none_is_healthy():
    fake = FakeRun((0, ""))
    assert hp.main(["containers-healthy"], run=fake) == 0
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == ["docker", "ps", "-aq"]
    assert_argv_contract(fake)


def test_containers_running_is_healthy():
    fake = FakeRun((0, "abc\n"), (0, "/web|running|always|\n"))
    assert hp.main(["containers-healthy"], run=fake) == 0


def test_containers_blank_inspect_line_is_skipped():
    fake = FakeRun((0, "abc\n"), (0, "\n/web|running|always|\n\n"))
    assert hp.main(["containers-healthy"], run=fake) == 0


def test_containers_restart_policy_down_is_unhealthy(capsys):
    fake = FakeRun((0, "abc\n"), (0, "/web|exited|always|\n/db|exited|unless-stopped|\n"))
    assert hp.main(["containers-healthy"], run=fake) == 1
    assert capsys.readouterr().out.splitlines() == ["/web", "/db"]


def test_containers_stopped_with_stale_unhealthy_health_is_healthy():
    fake = FakeRun((0, "abc\n"), (0, "/job|exited|no|unhealthy\n"))
    assert hp.main(["containers-healthy"], run=fake) == 0


def test_containers_empty_policy_unhealthy_is_unhealthy(capsys):
    fake = FakeRun((0, "abc\n"), (0, "/api|running||unhealthy\n"))
    assert hp.main(["containers-healthy"], run=fake) == 1
    assert capsys.readouterr().out.splitlines() == ["/api"]


def test_containers_on_failure_exited_is_healthy():
    fake = FakeRun((0, "abc\n"), (0, "/job|exited|on-failure|\n/x|exited|no|\n"))
    assert hp.main(["containers-healthy"], run=fake) == 0


def test_containers_unhealthy_health_is_unhealthy(capsys):
    fake = FakeRun((0, "abc\n"), (0, "/api|running|no|unhealthy\n"))
    assert hp.main(["containers-healthy"], run=fake) == 1
    assert capsys.readouterr().out.splitlines() == ["/api"]


def test_containers_inspect_format_is_one_argv_element():
    fake = FakeRun((0, "abc def\n"), (0, "/web|running|always|\n"))
    hp.main(["containers-healthy"], run=fake)
    inspect_argv = fake.calls[1][0]
    assert inspect_argv[:3] == ["docker", "inspect", "--format"]
    assert inspect_argv[3] == (
        "{{.Name}}|{{.State.Status}}|{{.HostConfig.RestartPolicy.Name}}|"
        "{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.State.ExitCode}}"
    )
    assert inspect_argv[4:] == ["abc", "def"]


@pytest.mark.parametrize("code", ["0", "137", "143"])
def test_containers_intended_stop_is_healthy(code, capsys):
    fake = FakeRun((0, "abc\n"), (0, f"/fb|exited|unless-stopped|unhealthy|{code}\n"))
    assert hp.main(["containers-healthy"], run=fake) == 0
    assert capsys.readouterr().out.splitlines() == [f"stopped-by-hand /fb exit {code}"]


def test_containers_on_failure_intended_stop_prints_nothing(capsys):
    fake = FakeRun((0, "abc\n"), (0, "/job|exited|on-failure||0\n"))
    assert hp.main(["containers-healthy"], run=fake) == 0
    assert capsys.readouterr().out == ""


def test_containers_running_prints_no_stopped_line(capsys):
    fake = FakeRun((0, "abc\n"), (0, "/api|running|always||0\n"))
    assert hp.main(["containers-healthy"], run=fake) == 0
    assert capsys.readouterr().out == ""


def test_containers_crashed_exit_is_unhealthy(capsys):
    fake = FakeRun((0, "abc\n"), (0, "/web|exited|always||1\n"))
    assert hp.main(["containers-healthy"], run=fake) == 1
    assert capsys.readouterr().out.splitlines() == ["/web"]


def test_containers_restarting_is_unhealthy(capsys):
    fake = FakeRun((0, "abc\n"), (0, "/loop|restarting|always||0\n"))
    assert hp.main(["containers-healthy"], run=fake) == 1
    assert capsys.readouterr().out.splitlines() == ["/loop"]


def test_containers_running_unhealthy_ignores_exit_code(capsys):
    fake = FakeRun((0, "abc\n"), (0, "/api|running|always|unhealthy|0\n"))
    assert hp.main(["containers-healthy"], run=fake) == 1
    assert capsys.readouterr().out.splitlines() == ["/api"]


def test_containers_intended_stop_beside_crash_names_only_crash(capsys):
    fake = FakeRun((0, "abc\n"), (0, "/fb|exited|always|unhealthy|143\n/web|exited|always||1\n"))
    assert hp.main(["containers-healthy"], run=fake) == 1
    assert capsys.readouterr().out.splitlines() == ["/web", "stopped-by-hand /fb exit 143"]


def test_containers_ps_failure_is_failed_read():
    assert hp.main(["containers-healthy"], run=FakeRun((1, ""))) == 2


def test_containers_inspect_failure_is_failed_read():
    assert hp.main(["containers-healthy"], run=FakeRun((0, "abc\n"), (1, ""))) == 2


def test_containers_timeout_is_failed_read():
    exc = subprocess.TimeoutExpired(cmd="docker", timeout=8)
    assert hp.main(["containers-healthy"], run=FakeRun(exc)) == 2


def test_containers_oserror_is_failed_read():
    assert hp.main(["containers-healthy"], run=FakeRun(OSError("no docker"))) == 2


# usage

def test_help_exits_zero(capsys):
    assert hp.main(["--help"]) == 0
    assert "host_probes.py" in capsys.readouterr().out


def test_no_arguments_is_usage_error(capsys):
    assert hp.main([]) == 2
    assert "usage" in capsys.readouterr().err


def test_unknown_subcommand_is_usage_error(capsys):
    assert hp.main(["reboot-everything"]) == 2
    assert "usage" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["uptime-over"],
        ["uptime-over", "1", "2"],
        ["last-boot-clean", "extra"],
        ["kernel-log-absent"],
        ["file-match-count-at-most", "p", "r"],
        ["no-failed-units", "x"],
        ["containers-healthy", "x"],
        ["containers-running-at-least"],
        ["no-failed-user-units-matching"],
        ["glob-count-at-least", "g"],
        ["http-status", "u"],
        ["ingress-status", "h", "/p", "200"],
    ],
)
def test_wrong_arg_count_is_usage_error(argv, capsys):
    assert hp.main(argv, run=FakeRun()) == 2
    assert "usage" in capsys.readouterr().err


def test_script_has_no_ipv4_address():
    text = SCRIPT.read_text()
    assert re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text) is None


# process-not-stuck

PNS_NAME = "media-encoder"


def fake_proc(root, pid, comm="media-encoder", utime=0, stime=0, start=5000, rchar=100,
              cmdline=("/usr/lib/media/media-encoder", "-i", "/data/in/file.bin", "-f", "dash")):
    d = root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "comm").write_text(comm + "\n")
    fields = ["S"] + ["0"] * 10 + [str(utime), str(stime)] + ["0"] * 6 + [str(start)] + ["0"] * 10
    (d / "stat").write_text("%d (%s) %s\n" % (pid, comm, " ".join(fields)))
    (d / "io").write_text("rchar: %d\nwchar: 0\n" % rchar)
    (d / "cmdline").write_bytes(b"\0".join(c.encode() for c in cmdline) + b"\0")


def pns(tmp_path, proc, state, now, quiet="900", name=PNS_NAME):
    return hp.main(
        ["process-not-stuck", name, quiet, str(state)],
        uptime_path=uptime_file(tmp_path),
        proc_root=str(proc),
        clock=lambda: float(now),
        ticks_per_second=100,
    )


def seed_state(state, entries):
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(entries))


def read_state(state):
    return json.loads(state.read_text())


def test_process_not_stuck_no_matching_process(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    state = tmp_path / "state" / "encoder.json"
    assert pns(tmp_path, proc, state, now=0) == 0
    assert read_state(state) == {}


def test_process_not_stuck_first_sight_records_pid(tmp_path):
    proc = tmp_path / "proc"
    fake_proc(proc, 4242, utime=500, stime=500, rchar=100)
    state = tmp_path / "state" / "encoder.json"
    assert pns(tmp_path, proc, state, now=0) == 0
    assert read_state(state) == {"4242": {"start": 5000, "rchar": 100, "since": 0, "cpu": 1000}}


def test_process_not_stuck_flags_stuck_transcoder(tmp_path, capsys):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242, rchar=100)
    assert pns(tmp_path, proc, state, now=0) == 0
    fake_proc(proc, 4242, utime=30000, stime=30000, rchar=100)
    assert pns(tmp_path, proc, state, now=900) == 1
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1
    assert out[0].startswith("pid=4242 ")
    assert "quiet=900s" in out[0]
    assert "input=/data/in/file.bin" in out[0]
    assert f"age={1000 - 50}s" in out[0]


def test_process_not_stuck_throttled_transcoder_is_healthy(tmp_path):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242, rchar=100)
    assert pns(tmp_path, proc, state, now=0) == 0
    fake_proc(proc, 4242, utime=5000, stime=5000, rchar=100)
    assert pns(tmp_path, proc, state, now=900) == 0


def test_process_not_stuck_cpu_boundary_is_inclusive(tmp_path):
    # Half the quiet window in CPU is stuck, one tick less is not.
    for cpu, expect in ((45000, 1), (44999, 0)):
        root = tmp_path / str(cpu)
        proc = root / "proc"
        state = root / "state" / "encoder.json"
        fake_proc(proc, 4242, rchar=100)
        assert pns(root, proc, state, now=0) == 0
        fake_proc(proc, 4242, utime=cpu // 2, stime=cpu - cpu // 2, rchar=100)
        assert pns(root, proc, state, now=900) == expect, cpu


def test_process_not_stuck_not_yet_quiet_long_enough(tmp_path):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242, rchar=100)
    assert pns(tmp_path, proc, state, now=0) == 0
    fake_proc(proc, 4242, utime=30000, stime=30000, rchar=100)
    assert pns(tmp_path, proc, state, now=899) == 0


def test_process_not_stuck_read_movement_restarts_window(tmp_path):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242, rchar=100)
    assert pns(tmp_path, proc, state, now=0) == 0
    fake_proc(proc, 4242, utime=30000, stime=30000, rchar=200)
    assert pns(tmp_path, proc, state, now=900) == 0
    assert read_state(state)["4242"]["since"] == 900
    fake_proc(proc, 4242, utime=60000, stime=60000, rchar=200)
    assert pns(tmp_path, proc, state, now=1799) == 0


def test_process_not_stuck_pid_reuse_is_treated_as_new(tmp_path):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    seed_state(state, {"4242": {"start": 4000, "rchar": 100, "since": 0, "cpu": 0}})
    fake_proc(proc, 4242, start=5000, utime=30000, stime=30000, rchar=100)
    assert pns(tmp_path, proc, state, now=900) == 0
    assert read_state(state)["4242"]["start"] == 5000


def test_process_not_stuck_gone_pid_is_dropped(tmp_path):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242, rchar=100)
    seed_state(state, {
        "4242": {"start": 5000, "rchar": 100, "since": 0, "cpu": 0},
        "999": {"start": 7000, "rchar": 100, "since": 0, "cpu": 0},
    })
    assert pns(tmp_path, proc, state, now=10) == 0
    assert set(read_state(state)) == {"4242"}


def test_process_not_stuck_other_names_are_never_judged(tmp_path):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 7, comm="media-server", utime=30000, stime=30000)
    assert pns(tmp_path, proc, state, now=0) == 0
    assert pns(tmp_path, proc, state, now=900) == 0
    assert read_state(state) == {}


def test_process_not_stuck_corrupt_state_resets(tmp_path, capsys):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("not json")
    assert pns(tmp_path, proc, state, now=0) == 0
    assert "host_probes: state reset" in capsys.readouterr().err


@pytest.mark.parametrize("bad", [{"4242": {}}, {"4242": {"start": 5000, "rchar": 100, "since": "x", "cpu": 0}}])
def test_process_not_stuck_wrong_shape_state_resets(tmp_path, capsys, bad):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(bad))
    assert pns(tmp_path, proc, state, now=0) == 0
    assert "host_probes: state reset" in capsys.readouterr().err


def test_process_not_stuck_unwritable_state_is_failed_read(tmp_path):
    proc = tmp_path / "proc"
    fake_proc(proc, 4242)
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        assert pns(tmp_path, proc, locked / "encoder.json", now=0) == 2
        assert not (locked / "encoder.json").exists()
    finally:
        locked.chmod(0o700)


def test_process_not_stuck_unreadable_io_is_failed_read(tmp_path):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242)
    io_file = proc / "4242" / "io"
    io_file.chmod(0)
    try:
        assert pns(tmp_path, proc, state, now=0) == 2
    finally:
        io_file.chmod(0o644)


@pytest.mark.parametrize("missing", ["comm", "stat", "io", "cmdline"])
def test_process_not_stuck_vanished_pid_is_skipped(tmp_path, missing):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242, rchar=100)
    fake_proc(proc, 5151, rchar=100)
    (proc / "5151" / missing).unlink()
    assert pns(tmp_path, proc, state, now=0) == 0
    assert set(read_state(state)) == {"4242"}


@pytest.mark.parametrize("quiet", ["x", "0"])
def test_process_not_stuck_bad_quiet_is_usage_error(tmp_path, quiet):
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242)
    assert pns(tmp_path, proc, state, now=0, quiet=quiet) == 2
    assert not state.exists()


def test_process_not_stuck_comm_with_paren_and_space_parses(tmp_path, capsys):
    name = "media) encoder"
    proc = tmp_path / "proc"
    state = tmp_path / "state" / "encoder.json"
    fake_proc(proc, 4242, comm=name, rchar=100)
    assert pns(tmp_path, proc, state, now=0, name=name) == 0
    fake_proc(proc, 4242, comm=name, utime=30000, stime=30000, rchar=100)
    assert pns(tmp_path, proc, state, now=900, name=name) == 1
    assert "cpu=600s" in capsys.readouterr().out


def test_process_not_stuck_invariant_fuzz(tmp_path):
    # Seed 0 alone already reaches every reset and hold outcome. Past that,
    # new seeds only add exact-boundary hits, which the inclusive-boundary
    # tests above pin directly, so 20 seeds keep a margin at a tenth the cost.
    for seed in range(20):
        rng = random.Random(seed)
        root = tmp_path / f"seed{seed}"
        proc = root / "proc"
        state = root / "state" / "encoder.json"
        now = 0
        cpu = 0
        rchar = 100
        ref = None  # (since, cpu, rchar) at the last reset
        for run in range(30):
            now += rng.randint(1, 400)
            cpu += rng.randint(0, 400) * 100
            moved = rng.random() < 0.3
            if moved:
                rchar += rng.randint(1, 50)
            fake_proc(proc, 4242, utime=cpu // 2, stime=cpu - cpu // 2, rchar=rchar)
            if ref is None or ref[2] != rchar:
                ref = (now, cpu, rchar)
                expect_stuck = False
            else:
                since, cpu_at, _ = ref
                expect_stuck = now - since >= 900 and (cpu - cpu_at) / 100 >= 0.5 * (now - since)
            code = pns(root, proc, state, now=now)
            assert (code == 1) == expect_stuck, f"seed {seed} run {run}"
            if moved:
                assert code == 0, f"seed {seed} run {run}: rchar moved but exit {code}"


# containers-running-at-least

def test_containers_running_at_least_healthy():
    fake = FakeRun((0, "a\nb\nc\n"))
    assert hp.main(["containers-running-at-least", "3"], run=fake) == 0
    assert fake.calls[0][0] == ["docker", "ps", "-q"]
    assert_argv_contract(fake)


def test_containers_running_below_minimum_is_unhealthy():
    assert hp.main(["containers-running-at-least", "4"], run=FakeRun((0, "a\nb\nc\n"))) == 1


def test_containers_running_ps_failure_is_failed_read():
    assert hp.main(["containers-running-at-least", "1"], run=FakeRun((1, ""))) == 2


def test_containers_running_bad_n_is_usage_error():
    assert hp.main(["containers-running-at-least", "x"], run=FakeRun()) == 2


# no-failed-user-units-matching

FAILED_LIST = "app-disk-daily-report.service loaded failed failed APP\nxdg-desktop-portal.service loaded failed failed P\n"


def test_no_failed_user_units_matching_healthy_when_only_others_failed():
    fake = FakeRun((0, FAILED_LIST))
    assert hp.main(["no-failed-user-units-matching", "^isaac-whisper-scheduler-digital-db"], run=fake) == 0
    assert fake.calls[0][0] == ["systemctl", "--user", "--failed", "--plain", "--no-legend"]
    assert_argv_contract(fake)


def test_no_failed_user_units_matching_unhealthy_on_match():
    assert hp.main(["no-failed-user-units-matching", "^app-"], run=FakeRun((0, FAILED_LIST))) == 1


def test_no_failed_user_units_matching_regex_reads_unit_name_not_description():
    out = "other.service loaded failed failed mentions app-thing\n"
    assert hp.main(["no-failed-user-units-matching", "^app-"], run=FakeRun((0, out))) == 0


def test_no_failed_user_units_matching_failed_read():
    assert hp.main(["no-failed-user-units-matching", "x"], run=FakeRun((1, ""))) == 2


def test_no_failed_user_units_matching_bad_regex_is_usage_error():
    assert hp.main(["no-failed-user-units-matching", "("], run=FakeRun()) == 2


# glob-count-at-least

def test_glob_count_at_least(tmp_path):
    for i in range(3):
        (tmp_path / f"video{i}").write_text("")
    pattern = str(tmp_path / "video*")
    assert hp.main(["glob-count-at-least", pattern, "3"]) == 0
    assert hp.main(["glob-count-at-least", pattern, "4"]) == 1


def test_glob_count_bad_n_is_usage_error(tmp_path):
    assert hp.main(["glob-count-at-least", str(tmp_path / "*"), "-1"]) == 2


# http-status

class FakeResponse:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_http_status_matches():
    assert hp.http_status("http://h/x", "200", opener=lambda url, timeout: FakeResponse(200)) == 0


def test_http_status_other_code_is_unhealthy():
    assert hp.http_status("http://h/x", "404", opener=lambda url, timeout: FakeResponse(200)) == 1


def test_http_status_error_code_is_read_as_status():
    def opener(url, timeout):
        raise hp.urllib.error.HTTPError(url, 406, "Not Acceptable", {}, None)
    assert hp.http_status("http://h/x", "406", opener=opener) == 0
    assert hp.http_status("http://h/x", "200", opener=opener) == 1


def test_http_status_refused_is_failed_read():
    def opener(url, timeout):
        raise hp.urllib.error.URLError(ConnectionRefusedError())
    with pytest.raises(hp.ReadFailed):
        hp.http_status("http://h/x", "200", opener=opener)


def test_http_status_bad_code_and_url_are_usage_errors():
    assert hp.main(["http-status", "http://h/x", "99"]) == 2
    assert hp.main(["http-status", "ftp://h/x", "200"]) == 2


def test_http_status_default_opener_ignores_proxy_env(monkeypatch):
    seen = {}

    def build_opener(*handlers):
        seen["proxies"] = [h.proxies for h in handlers if isinstance(h, hp.urllib.request.ProxyHandler)]
        return type("O", (), {"open": staticmethod(lambda url, timeout: FakeResponse(200))})()
    monkeypatch.setattr(hp.urllib.request, "build_opener", build_opener)
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:3128")
    assert hp.http_status("http://h/x", "200") == 0
    assert seen["proxies"] == [{}]


# ingress-status

def test_ingress_status_bad_path_is_usage_error():
    assert hp.main(["ingress-status", "h", "x", "200", "/nonexistent-ca"]) == 2


def test_ingress_status_missing_cafile_is_failed_read(tmp_path):
    assert hp.main(["ingress-status", "h", "/x", "200", str(tmp_path / "none.pem")]) == 2


class FakeHTTPS:
    made = []

    def __init__(self, host, port, context=None, timeout=None):
        self.host, self.port, self.context, self.timeout = host, port, context, timeout
        self._create_connection = None
        self.status = FakeHTTPS.status
        FakeHTTPS.made.append(self)

    def request(self, method, path):
        self.sent = (method, path)
        if isinstance(self.status, BaseException):
            raise self.status

    def getresponse(self):
        return FakeResponse(self.status)

    def close(self):
        self.closed = True


@pytest.fixture
def fake_https(monkeypatch):
    FakeHTTPS.made = []
    monkeypatch.setattr(hp.http.client, "HTTPSConnection", FakeHTTPS)
    monkeypatch.setattr(hp.ssl, "create_default_context", lambda cafile: ("ctx", cafile))
    return FakeHTTPS


def test_ingress_status_matches_and_keeps_host_for_sni(fake_https):
    fake_https.status = 406
    assert hp.main(["ingress-status", "hub.example", "/metrics-mcp", "406", "/ca.pem"]) == 0
    conn = fake_https.made[0]
    assert (conn.host, conn.port, conn.context) == ("hub.example", 443, ("ctx", "/ca.pem"))
    assert conn.sent == ("GET", "/metrics-mcp")
    assert conn.closed is True
    assert conn._create_connection is not None


def test_ingress_status_other_code_is_unhealthy(fake_https):
    fake_https.status = 502
    assert hp.main(["ingress-status", "hub.example", "/metrics-mcp", "406", "/ca.pem"]) == 1


def test_ingress_status_connection_error_is_failed_read(fake_https):
    fake_https.status = ConnectionRefusedError()
    assert hp.main(["ingress-status", "hub.example", "/metrics-mcp", "406", "/ca.pem"]) == 2


def test_ingress_status_connects_to_localhost(monkeypatch):
    seen = {}

    def create_connection(addr, timeout=None, source_address=None):
        seen["addr"] = addr
        raise ConnectionRefusedError()
    monkeypatch.setattr(hp.socket, "create_connection", create_connection)
    monkeypatch.setattr(hp.ssl, "create_default_context", lambda cafile: hp.ssl.SSLContext(hp.ssl.PROTOCOL_TLS_CLIENT))
    assert hp.main(["ingress-status", "hub.example", "/x", "200", "/ca.pem"]) == 2
    assert seen["addr"] == ("localhost", 443)


# user-units-active

@pytest.mark.parametrize("out,code", [
    ("active\n\nactive\n", 0),
    ("active\n\ninactive\n", 1),
    ("failed\n\nactive\n", 1),
    ("active\n", 2),
])
def test_user_units_active_needs_every_unit(out, code):
    assert hp.main(["user-units-active", "a.timer", "b.timer"], run=FakeRun((0, out))) == code


def test_user_units_active_needs_a_unit_and_a_good_read():
    assert hp.main(["user-units-active"], run=FakeRun()) == 2
    assert hp.main(["user-units-active", "a.timer"], run=FakeRun((1, ""))) == 2
