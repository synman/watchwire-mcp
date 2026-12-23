"""Checks the image and the example compose file. No network."""

import os
import re

import pytest
import yaml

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
    import tomllib
    with open(os.path.join(APP_DIR, "pyproject.toml"), "rb") as fh:
        project = tomllib.load(fh)
    assert project["tool"]["setuptools"]["packages"]["find"]["include"] == ["watchwire_mcp*"]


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


def test_healthcheck_passes_only_on_406_from_the_local_mcp_path(service):
    code = service["healthcheck"]["test"][-1]
    assert "http://127.0.0.1:8793/mcp" in code
    assert "sys.exit(0 if x.code == 406 else 1)" in code


def test_dockerfile_installs_gh():
    with open(DOCKERFILE, encoding="utf-8") as fh:
        text = fh.read()
    assert re.search(r"apt-get install[^\n]*\bgh\b", text)


def test_the_deploy_renders_every_unit_token():
    """Run deploy.sh's own sed line on the unit; ssh drops empty arguments, so optional values stay prefixed."""
    import subprocess
    with open(os.path.join(APP_DIR, "deploy", "deploy.sh"), encoding="utf-8") as fh:
        line = next(text for text in fh if text.startswith("sed -e") and "@OWNER@" in text)
    program = line.split(' "$1/deploy/$2"')[0] + ' "$2"'
    unit = os.path.join(APP_DIR, "deploy", "watchwire-mcp.service")
    args = ["app", unit, "u", "py", "state", "8791", "w.example.test", "node-a,node-b", "relay@node-b", "ops",
            "servers:", "urls:a=https://a.example.test/mcp", "probes:p.example.test,127.0.0.1", "tags:helper,robot"]
    done = subprocess.run(["bash", "-uc", program, "bash", *args], capture_output=True, text=True, check=True)
    body = [row for row in done.stdout.splitlines() if not row.startswith("#")]
    for row in ("WATCHWIRE_HOSTS=node-a,node-b", "WATCHWIRE_SENDER=relay@node-b", "WATCHWIRE_OWNER=ops",
                "WATCHWIRE_MCP_SERVERS=", "WATCHWIRE_MCP_URLS=a=https://a.example.test/mcp",
                "WATCHWIRE_PROBE_HOSTS=p.example.test,127.0.0.1", "WATCHWIRE_AGENT_TAGS=helper,robot"):
        assert "Environment=" + row in body, row
    assert not [row for row in body if re.search(r"@[A-Z_]+@", row)]
