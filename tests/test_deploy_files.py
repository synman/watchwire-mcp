"""Checks the image and the example compose file. No network."""

import os
import plistlib
import re
import subprocess
import sys
import urllib.error
import urllib.request

import pytest
import yaml

from watchwire_mcp import server

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE = os.path.join(APP_DIR, "deploy", "compose.example.yaml")
DOCKERFILE = os.path.join(APP_DIR, "Dockerfile")

ENV_EXPECTED = {
    "WATCHWIRE_HOSTS": "laptop-1,agents-1,watch-1,nas-1",
    "WATCHWIRE_SENDER": "watchwire-relay@watch-1",
    "WATCHWIRE_OWNER": "ops@laptop-1",
    "WATCHWIRE_AGENT_URL": "http://127.0.0.1:24999",
    "WATCHWIRE_DB": "/data/watchwire.db",
    "WATCHWIRE_PORT": "8793",
    "WATCHWIRE_BIND": "127.0.0.1",
    "WATCHWIRE_ALLOWED_HOSTS": "127.0.0.1:8793,localhost:8793",
    "WATCHWIRE_PROBE_HOSTS": "127.0.0.1,printer-1.example.com,192.0.2.24",
    "WATCHWIRE_MCP_SERVERS": "wiki-mcp,tickets-mcp,rooms-mcp",
    "WATCHWIRE_MCP_URLS": "wiki-mcp=https://wiki.example.com/mcp,"
                          "tickets-mcp=https://tickets.example.com/mcp,"
                          "rooms-mcp=https://rooms.example.com/mcp,"
                          "kb-mcp=http://127.0.0.1:8776/kb-mcp",
}
SECRET_KEYS = ("WATCHWIRE_ADMIN_TOKEN", "WATCHWIRE_RELAY_BEARER", "GH_TOKEN", "ROOMS_BEARER")
SECRET_SOURCES = [
    {"source": "watchwire_admin_token", "target": "WATCHWIRE_ADMIN_TOKEN"},
    {"source": "watchwire_relay_bearer", "target": "WATCHWIRE_RELAY_BEARER"},
    {"source": "gh_token", "target": "GH_TOKEN"},
    {"source": "rooms_bearer", "target": "WATCHWIRE_MCP_BEARER.rooms-mcp"},
]
TOP_LEVEL_SECRETS = {
    "watchwire_admin_token": {"environment": "WATCHWIRE_ADMIN_TOKEN"},
    "watchwire_relay_bearer": {"environment": "WATCHWIRE_RELAY_BEARER"},
    "gh_token": {"environment": "GH_TOKEN"},
    "rooms_bearer": {"environment": "ROOMS_BEARER"},
}


@pytest.fixture(scope="module")
def compose():
    with open(COMPOSE, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


@pytest.fixture(scope="module")
def service(compose):
    services = compose["services"]
    assert len(services) == 1
    return next(iter(services.values()))


def test_pyproject_packages_only_watchwire_mcp():
    # The image copies pusher/ beside watchwire_mcp/; without an explicit find rule,
    # setuptools sees two top-level packages and `pip install .` fails the build.
    with open(os.path.join(APP_DIR, "pyproject.toml"), encoding="utf-8") as fh:
        text = fh.read()
    find = re.search(r"^\[tool\.setuptools\.packages\.find\]\n(.*?)(?=^\[|\Z)", text, re.S | re.M)
    assert find and re.search(r'^include = \["watchwire_mcp\*"\]$', find.group(1), re.M)


def test_dockerfile_copies_the_pusher():
    with open(DOCKERFILE, encoding="utf-8") as fh:
        assert "COPY pusher ./pusher" in fh.read().splitlines()


def test_one_service_named_watchwire_mcp(compose):
    assert list(compose["services"]) == ["watchwire-mcp"]


def test_container_name(service):
    assert service["container_name"] == "watchwire-mcp"


def test_no_build_key(service):
    assert "build" not in service


def test_image_ends_with_latest_tag(service):
    assert service["image"].endswith("watchwire-mcp:latest")


def test_host_networking(service):
    assert service["network_mode"] == "host"


def test_the_stop_limit_outlasts_the_service_own_waits(service):
    with open(os.path.join(APP_DIR, "docs", "install-guide.md"), encoding="utf-8") as fh:
        guide = re.findall(r"^ +stop_grace_period: (\d+)s$", fh.read(), re.M)
    assert guide == [service["stop_grace_period"].removesuffix("s")]
    assert int(guide[0]) > server.STOP_REQUESTS_SECONDS + server.STOP_POLLER_SECONDS


def test_healthcheck_present(service):
    assert "healthcheck" in service


def test_environment_has_exactly_the_expected_keys(service):
    assert set(service["environment"]) == set(ENV_EXPECTED)


@pytest.mark.parametrize("key", list(ENV_EXPECTED), ids=list(ENV_EXPECTED))
def test_environment_value(service, key):
    assert service["environment"][key] == ENV_EXPECTED[key]


def test_secret_keys_are_not_in_the_container_environment(service):
    assert not set(SECRET_KEYS) & set(service["environment"])


def test_service_mounts_the_secret_files_in_order(service):
    assert service["secrets"] == SECRET_SOURCES


def test_top_level_secrets_map_each_source_to_its_environment_key(compose):
    assert compose["secrets"] == TOP_LEVEL_SECRETS


def test_dockerfile_cmd_runs_server():
    with open(DOCKERFILE, encoding="utf-8") as fh:
        lines = [line.strip() for line in fh]
    assert any(line.startswith("CMD") and "watchwire_mcp.server" in line for line in lines)


def test_dockerfile_has_user_line():
    with open(DOCKERFILE, encoding="utf-8") as fh:
        lines = [line.strip() for line in fh]
    assert any(line.startswith("USER ") for line in lines)


def test_restart_policy_unless_stopped(service):
    assert service["restart"] == "unless-stopped"


def test_an_image_updater_never_rolls_the_container(service):
    assert service["labels"] == {"example.auto-update": "false"}


def test_runs_as_uid_1000(service):
    assert service["user"] == "1000:1000"


def test_state_volume_maps_host_state_to_data(service):
    assert service["volumes"] == ["/data/watchwire/state:/data"]


def test_healthcheck_passes_only_on_405_or_406_from_the_local_mcp_path(service):
    code = service["healthcheck"]["test"][-1]
    assert "http://127.0.0.1:8793/mcp" in code
    assert "sys.exit(0 if x.code in (405, 406) else 1)" in code


def probe_exit(service, monkeypatch, fake):
    """Run the healthcheck's python source with urlopen stubbed; return its exit code."""
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    try:
        exec(service["healthcheck"]["test"][-1], {})
    except SystemExit as exit_:
        return exit_.code
    raise AssertionError("healthcheck returned without exiting")


@pytest.mark.parametrize("status, expected", [(405, 0), (406, 0), (404, 1), (421, 1), (500, 1)])
def test_healthcheck_exits_0_only_on_405_or_406_http_errors(service, monkeypatch, status, expected):
    def fake(url, timeout=None):
        raise urllib.error.HTTPError(url, status, "status", {}, None)

    assert probe_exit(service, monkeypatch, fake) == expected


def test_healthcheck_exits_1_on_a_200_answer(service, monkeypatch):
    assert probe_exit(service, monkeypatch, lambda url, timeout=None: object()) == 1


def test_healthcheck_exits_1_on_a_url_error(service, monkeypatch):
    def fake(url, timeout=None):
        raise urllib.error.URLError("refused")

    assert probe_exit(service, monkeypatch, fake) == 1


def test_dockerfile_installs_gh():
    with open(DOCKERFILE, encoding="utf-8") as fh:
        text = fh.read()
    assert re.search(r"apt-get install[^\n]*\bgh\b", text)


def render_unit(args, cwd=None):
    """Run deploy.sh's own sed line on one unit and return its rows, comments left out: a comment names the tokens.

    An old bash reads a missing argument as empty and a new one stops, so the count is checked here first."""
    import subprocess
    with open(os.path.join(APP_DIR, "deploy", "deploy.sh"), encoding="utf-8") as fh:
        line = next(text for text in fh if text.startswith("sed -e") and "@OWNER@" in text)
    program = line.split(' "$1/deploy/$2"')[0] + ' "$2"'
    assert len(args) == max(int(n) for n in re.findall(r"\$\{?([0-9]+)", program))
    done = subprocess.run(["bash", "-uc", program, "bash", *args], capture_output=True, text=True, check=True, cwd=cwd)
    return [row for row in done.stdout.splitlines() if not row.startswith("#")]


def test_the_deploy_renders_every_unit_token():
    """ssh drops empty arguments, so optional values stay prefixed."""
    unit = os.path.join(APP_DIR, "deploy", "watchwire-mcp.service")
    args = ["app", unit, "u", "py", "state", "8791", "w.example.test", "node-a,node-b", "relay@node-b", "ops",
            "servers:", "urls:a=https://a.example.test/mcp", "probes:p.example.test,127.0.0.1", "tags:helper,robot", "floor:4h",
            "agent:http://127.0.0.1:24999", "entry:relay-entry"]
    body = render_unit(args)
    for row in ("WATCHWIRE_HOSTS=node-a,node-b", "WATCHWIRE_SENDER=relay@node-b", "WATCHWIRE_OWNER=ops",
                "WATCHWIRE_MCP_SERVERS=", "WATCHWIRE_MCP_URLS=a=https://a.example.test/mcp",
                "WATCHWIRE_PROBE_HOSTS=p.example.test,127.0.0.1", "WATCHWIRE_AGENT_TAGS=helper,robot",
                "WATCHWIRE_TIMER_FLOOR=4h", "WATCHWIRE_AGENT_URL=http://127.0.0.1:24999",
                "WATCHWIRE_RELAY_BEARER_ENTRY=relay-entry"):
        assert "Environment=" + row in body, row
    assert not [row for row in body if re.search(r"@[A-Z_]+@", row)]


def test_the_deploy_passes_each_optional_value_in_the_place_the_render_reads_it():
    """The render takes optional values by number and strips a prefix, so a swapped pair would leave both prefixes in."""
    with open(os.path.join(APP_DIR, "deploy", "deploy.sh"), encoding="utf-8") as fh:
        rows = fh.read().splitlines()
    read = re.findall(r"\$\{(\d+)#([a-z]+):\}", next(row for row in rows if row.startswith("sed -e") and "@OWNER@" in row))
    passed = re.findall(r'"([a-z]+):\$', next(row for row in rows if '"servers:$MCP_SERVERS"' in row))
    assert len(read) == 7 and [(int(place), name) for place, name in read] == list(enumerate(passed, 11))


DEPLOY_SITE = {"HOST": "nowhere.invalid", "PUBLIC_HOST": "w.example.test", "HOSTS": "node-a",
               "SENDER": "relay@node-b", "OWNER": "ops"}


@pytest.mark.parametrize("agent, entry, refusal", [
    ("http://127.0.0.1:24999", "", "together, or neither"), ("", "relay-entry", "together, or neither"),
    ("http://127.0.0.1:24999/path", "e", "AGENT_URL is not http"), ("ftp://a.example.test", "e", "AGENT_URL is not http"),
    ("http://a.example.test", "e", "AGENT_URL is not http"), ("http://127.0.0.1.example.test", "e", "AGENT_URL is not http"),
    ("https://a.example.test", "relay entry", "is not a vault entry name"),
    ("https://a.example.test", "e|s", "is not a vault entry name"),
    ("", "", None), ("https://a.example.test", "relay-entry", None), ("http://localhost:24999", "relay-entry", None),
    ("http://127.0.0.1:24999", "relay-entry", None)])
def test_the_deploy_takes_an_agent_url_and_its_vault_entry_only_together(agent, entry, refusal):
    """Read before any ssh: the run stops at the first bad setting. With none it goes on to look for the commit."""
    import subprocess
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "WATCHWIRE_DEPLOY_AGENT_URL": agent,
           "WATCHWIRE_DEPLOY_RELAY_BEARER_ENTRY": entry, **{"WATCHWIRE_DEPLOY_" + k: v for k, v in DEPLOY_SITE.items()}}
    done = subprocess.run(["bash", os.path.join(APP_DIR, "deploy", "deploy.sh")], env=env, capture_output=True, text=True)
    if refusal is None:
        assert "REFUSED: --expect" in done.stdout or "not a git repository" in done.stderr, done.stdout + done.stderr
    else:
        assert done.returncode == 2 and refusal in done.stdout.splitlines()[0], done.stdout


ROTATE_DEFAULTS = ("Environment=WATCHWIRE_LOG_MAX_BYTES=10485760", "Environment=WATCHWIRE_LOG_KEEP=5",
                   "Environment=WATCHWIRE_LOG_MAX_DAYS=14")


def read_deploy(name):
    with open(os.path.join(APP_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def test_the_rotate_service_names_the_log_under_the_state_dir_and_the_default_settings():
    text = read_deploy("deploy/watchwire-logrotate.service")
    rows = text.splitlines()
    assert "ExecStart=@PYTHON@ @APP_DIR@/deploy/rotate_log.py @STATE_DIR@/watchwire-mcp.log" in rows
    for row in ROTATE_DEFAULTS:
        assert row in rows, row


def test_the_rotate_timer_is_hourly_and_persistent():
    rows = read_deploy("deploy/watchwire-logrotate.timer").splitlines()
    assert "OnCalendar=hourly" in rows
    assert "Persistent=true" in rows
    assert "WantedBy=timers.target" in rows


def test_deploy_renders_enables_and_probes_the_rotate_timer():
    text = read_deploy("deploy/deploy.sh")
    assert 'render_unit watchwire-logrotate.service watchwire-logrotate.service' in text
    assert 'render_unit watchwire-logrotate.timer watchwire-logrotate.timer' in text
    rows = text.splitlines()  # whole command rows: the header comment names both commands too
    enable = "remote 'systemctl --user enable --now watchwire-logrotate.timer' || echo \"    could not enable watchwire-logrotate.timer\""
    assert enable in rows
    # A log job never blocks the server: the timer is enabled only after the server started and was probed.
    assert rows.index("remote 'systemctl --user start \"$1\"' \"$UNIT\"") < rows.index("trap - EXIT") < rows.index(enable)
    assert "remote 'state=$(systemctl --user is-active watchwire-logrotate.timer || true)" in rows
    assert '[ "$state" = active ] || { echo "watchwire-logrotate.timer is not active: the log would never rotate"; exit 1; }\'' in rows


@pytest.mark.parametrize("name", ["deploy/watchwire-logrotate.service", "deploy/watchwire-logrotate.timer"])
def test_every_token_in_the_rotate_templates_is_one_deploy_replaces(name):
    """The sed program deploy.sh runs for every unit, applied to the rotate templates."""
    args = ["app", os.path.basename(name), "u", "py", "state", "8791", "w.example.test", "node-a",
            "relay@node-a", "ops", "servers:", "urls:", "probes:", "tags:", "floor:", "agent:", "entry:"]
    body = render_unit(args, cwd=os.path.join(APP_DIR, "deploy"))
    assert not [row for row in body if re.search(r"@[A-Z_]+@", row)]


def test_the_mac_pusher_example_asks_launchd_for_an_app_priority():
    """Without it launchd runs the pusher and every probe it starts at a lower priority, and on a busy Mac a
    probe then runs past its time limit and reads as unread."""
    plist = plistlib.loads(read_deploy("pusher/watchwire-push.plist.example").encode())
    assert plist["ProcessType"] == "Interactive"


def test_the_pusher_rotation_examples_hold_the_settings_and_the_hourly_schedule():
    service = read_deploy("pusher/watchwire-push-rotate.service.example").splitlines()
    for row in ROTATE_DEFAULTS:
        assert row in service, row
    assert "ExecStart=<python-path> <rotate-script-path> <log-path>" in service
    timer = read_deploy("pusher/watchwire-push-rotate.timer.example").splitlines()
    assert "OnCalendar=hourly" in timer
    plist = read_deploy("pusher/watchwire-push-rotate.plist.example")
    for key, value in (("WATCHWIRE_LOG_MAX_BYTES", "10485760"), ("WATCHWIRE_LOG_KEEP", "5"),
                       ("WATCHWIRE_LOG_MAX_DAYS", "14")):
        assert f"<key>{key}</key>\n        <string>{value}</string>" in plist, key
    assert "<integer>3600</integer>" in plist
    assert "<string>&lt;stdout-log-path&gt;</string>" in plist
    assert "<string>&lt;stderr-log-path&gt;</string>" in plist


def test_the_outside_check_has_an_hourly_job_that_rotates_the_log_it_writes(tmp_path):
    """Runs the example job's own arguments and settings on a log one byte over the size it names."""
    check = plistlib.loads(read_deploy("outside/outside-check.plist.example").encode())
    job = plistlib.loads(read_deploy("outside/outside-check-rotate.plist.example").encode())
    assert check["StandardErrorPath"] == check["StandardOutPath"] == job["ProgramArguments"][-1] == "<log-path>"
    assert job["StartInterval"] == 3600
    assert job["Label"] != check["Label"]
    assert {f"Environment={key}={value}" for key, value in job["EnvironmentVariables"].items()} == set(ROTATE_DEFAULTS)
    log = tmp_path / "outside-check.log"
    log.write_bytes(b"x" * (int(job["EnvironmentVariables"]["WATCHWIRE_LOG_MAX_BYTES"]) + 1))
    real = {"<python-path>": sys.executable, "<log-path>": str(log),
            "<rotate-script-path>": os.path.join(APP_DIR, "deploy", "rotate_log.py")}
    done = subprocess.run([real[arg] for arg in job["ProgramArguments"]], env=job["EnvironmentVariables"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert log.stat().st_size == 0
    assert (tmp_path / "outside-check.log.1.gz").exists()


@pytest.mark.parametrize("where", ["live log", "newest rotated file", "nowhere"])
def test_the_start_line_probe_reads_the_newest_rotated_file_too(tmp_path, where):
    # Runs the probe's own shell text, cut from deploy.sh, against a state directory made here.
    import gzip
    import re
    import subprocess
    text = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy", "deploy.sh"),
                encoding="utf-8").read()
    found = re.search(r"log said it started\"\nremote '(.*?)' \"\$PORT\" \"\$REMOTE_STATE\"", text, re.S)
    assert found, "the probe step moved; point this test at it"
    state = tmp_path / "state"
    state.mkdir()
    (state / "watchwire.db").write_bytes(b"x")
    line = b"2026-01-01 00:00:00,000 INFO watchwire_mcp.server watchwire-mcp starting port=8791\n"
    (state / "watchwire-mcp.log").write_bytes(line if where == "live log" else b"")
    if where == "newest rotated file":
        (state / "watchwire-mcp.log.1.gz").write_bytes(gzip.compress(line))
    done = subprocess.run(["bash", "-c", found.group(1), "probe", "8791", "state"],
                          env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]}, capture_output=True, text=True)
    assert (done.returncode == 0) == (where != "nowhere"), done.stdout + done.stderr


def test_container_logs_rotate_by_the_runtime_json_file_caps(service):
    # The container runtime keeps the log, not rotate_log.py: cap it at 10 MiB and 5 files, as the docs say,
    # with the rotated files compressed.
    assert service["logging"] == {"driver": "json-file",
                                  "options": {"max-size": "10m", "max-file": "5", "compress": "true"}}
