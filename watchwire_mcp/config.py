"""Configuration for watchwire-mcp: served hosts, environment-driven paths, logging setup."""

import ipaddress
import logging
import os
import re
import urllib.parse

from watchwire_mcp import log_switch

VERSION = "0.5.13"
RELAY_SESSION = "watchwire-relay"
_MCP_URLS_REFUSAL = ("WATCHWIRE_MCP_URLS must be name=url pairs, each name once, each url https or http to a "
                     "loopback host, with no credential, query or fragment")
_MCP_BEARERS_REFUSAL = ("WATCHWIRE_MCP_BEARERS must be name=bearer pairs and each WATCHWIRE_MCP_BEARER.<name> file one "
                        "bearer, each name once, no space in a bearer")
_TIMER_FLOOR_REFUSAL = "WATCHWIRE_TIMER_FLOOR must be a whole number and a unit, such as 4h, and at most 366 days"
_AGENT_URL_REFUSAL = "WATCHWIRE_AGENT_URL must be https, or http to a loopback host, with no path"

log = logging.getLogger(__name__)
_configured = False
SECRET_NAMES = ("ADMIN_TOKEN", "RELAY_BEARER", "PROBE_BASIC_AUTH", "MCP_BEARERS")
SECRET_FILE_DIR = "/run/secrets"
SECRET_FILE_NAMES = ("WATCHWIRE_ADMIN_TOKEN", "WATCHWIRE_RELAY_BEARER", "WATCHWIRE_PROBE_BASIC_AUTH",
                     "WATCHWIRE_MCP_BEARERS", "GH_TOKEN")
MCP_BEARER_FILE_PREFIX = "WATCHWIRE_MCP_BEARER."
_secrets = None
_mcp_bearer_files = {}


def env(name, default=None):
    key = "WATCHWIRE_" + name
    if key in os.environ:
        return os.environ[key]
    return default


def take_secrets():
    """Read the secret names from the environment once, then remove them so no subprocess inherits them."""
    global _secrets
    taken = {}
    for name in SECRET_NAMES:
        key = "WATCHWIRE_" + name
        if key in os.environ:
            taken[name] = os.environ.pop(key)
    _secrets = taken


def load_secret_files(root=SECRET_FILE_DIR):
    """Copy each secret file under root into the process environment, before take_secrets.

    The compose deploy writes each secret to a file named after its environment variable, so the
    container environment never holds it. A value already in the environment wins. take_secrets then
    removes the WATCHWIRE_ ones again; GH_TOKEN stays for gh but is not in the container's env or the
    start-time /proc/1/environ block. A file named WATCHWIRE_MCP_BEARER.<server> holds that one server's
    bearer; it is kept here, never in the environment, and mcp_bearers checks it.
    """
    global _mcp_bearer_files
    _mcp_bearer_files = {}
    for entry in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        if entry.startswith(MCP_BEARER_FILE_PREFIX):
            try:
                with open(os.path.join(root, entry), encoding="utf-8") as fh:
                    value = fh.read().strip()
            except (OSError, UnicodeDecodeError):
                log.warning("secret file %s unreadable", entry)
                value = ""  # mcp_bearers refuses a blank one, so an unreadable file stops the start
            _mcp_bearer_files[entry[len(MCP_BEARER_FILE_PREFIX):]] = value
    for name in SECRET_FILE_NAMES:
        path = os.path.join(root, name)
        if name in os.environ or not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip()
        except OSError:
            log.warning("secret file %s unreadable", name)
            continue
        if value:
            os.environ[name] = value


def secret(name):
    """The taken value once take_secrets ran, else the environment value. None when unset."""
    if _secrets is None:
        return env(name)
    return _secrets.get(name)


def _hosts_from_env():
    raw = env("HOSTS")
    if raw is None:
        return ()
    hosts = tuple(host.strip() for host in raw.split(",") if host.strip())
    if not hosts:
        raise ValueError("WATCHWIRE_HOSTS names no host")
    return hosts


HOSTS = _hosts_from_env()
SENDER = (env("SENDER") or "").strip()


def missing_settings():
    """The settings that say which site this instance serves and that have no value. The server starts only
    when this is empty; importing the module never fails, because the pusher imports it without them."""
    held = (("WATCHWIRE_HOSTS", HOSTS), ("WATCHWIRE_SENDER", SENDER))
    return [name for name, value in held if not value]


def hosts_text():
    if len(HOSTS) < 2:
        return "".join(HOSTS)
    return ", ".join(HOSTS[:-1]) + " or " + HOSTS[-1]


def isaac_root():
    return os.path.expanduser(env("ISAAC_ROOT") or "~/ai/claude-isaac")


def db_path():
    value = env("DB")
    if value:
        return os.path.expanduser(value)
    return os.path.expanduser("~/.watchwire-mcp/watchwire.db")


def bind():
    return env("BIND") or "127.0.0.1"


def port():
    return int(env("PORT", "8791"))


def public_host():
    """The hostname the ingress serves the service at, or None when unset."""
    value = env("PUBLIC_HOST")
    if value is None or not value.strip():
        return None
    return value.strip()


def allowed_hosts():
    raw = env("ALLOWED_HOSTS")
    if raw is None:
        hosts = [public_host()] if public_host() else []
        return hosts + ["127.0.0.1:%d" % port(), "localhost:%d" % port()]
    return [host.strip() for host in raw.split(",") if host.strip()]


def owner_host_ok(owner):
    if not isinstance(owner, str) or owner.count("@") != 1:
        return False
    name, host = owner.split("@")
    return bool(name) and bool(host) and host in HOSTS


def owner_refusal(owner):
    """Why an owner is refused, and the setting that serves another host."""
    return ("owner host not served: %s. Served here: %s. WATCHWIRE_HOSTS adds a host; to get one added, ask %s"
            % (owner, hosts_text(), owner_contact()))


def agent_url():
    """The host agent's base url, or None when unset. Only https, or http to a loopback host, with no path."""
    raw = (env("AGENT_URL") or "").strip()
    if not raw:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        parts.port  # raises ValueError on a malformed port
    except ValueError:
        raise ValueError(_AGENT_URL_REFUSAL) from None
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host or "@" in parts.netloc:
        raise ValueError(_AGENT_URL_REFUSAL)
    if "?" in raw or "#" in raw or parts.path not in ("", "/"):
        raise ValueError(_AGENT_URL_REFUSAL)
    if parts.scheme == "http" and not _is_loopback(host):
        raise ValueError(_AGENT_URL_REFUSAL)
    return parts.scheme + "://" + parts.netloc


def _is_loopback(host):
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError as exc:
        log.debug("%s skipped %s", "_is_loopback", type(exc).__name__)
        return False


def relay_bearer():
    value = (secret("RELAY_BEARER") or "").strip()
    return value or None


def relay_bearer_entry():
    """The vault entry that holds the relay bearer, or None. It is read only when no bearer is given."""
    return (env("RELAY_BEARER_ENTRY") or "").strip() or None


def keep_relay_bearer(value):
    """Hold a bearer read from the vault where relay_bearer finds it. Call it after take_secrets."""
    _secrets["RELAY_BEARER"] = value


def timer_floor():
    """The shortest repeat a timer may have, such as 4h, from WATCHWIRE_TIMER_FLOOR, or None when unset.
    Raises ValueError, without echoing the value, on one that is no length of time."""
    from watchwire_mcp.adapters import timer
    value = (env("TIMER_FLOOR") or "").strip()
    if not value:
        return None
    try:
        timer.seconds(value, "floor")
    except ValueError:
        raise ValueError(_TIMER_FLOOR_REFUSAL) from None
    return value


def owner_contact():
    """The session an agent asks to wire something, from WATCHWIRE_OWNER."""
    return (env("OWNER") or "").strip() or "this service's owner"


def mcp_urls():
    """MCP server name -> its full URL, from WATCHWIRE_MCP_URLS (name=url, comma-separated), for servers that
    do not share the MCP base. Each gets a bearer, so only https, or http to a loopback host, is taken.
    Raises ValueError, without echoing the value, on an entry that is not that."""
    urls = {}
    for item in (env("MCP_URLS") or "").split(","):
        if not item.strip():
            continue
        name, sep, url = (part.strip() for part in item.partition("="))
        try:
            parts = urllib.parse.urlsplit(url)
            parts.port  # raises ValueError on a malformed port
        except ValueError:
            raise ValueError(_MCP_URLS_REFUSAL) from None
        host = parts.hostname or ""
        if (not sep or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or name in urls or not host
                or "@" in parts.netloc or parts.query or parts.fragment
                or not (parts.scheme == "https" or (parts.scheme == "http" and _is_loopback(host)))):
            raise ValueError(_MCP_URLS_REFUSAL)
        urls[name] = url
    return urls


def mcp_url(mount):
    """Where one MCP server is: its own entry in WATCHWIRE_MCP_URLS, else <MCP base>/<mount>, else None."""
    own = mcp_urls().get(mount)
    if own:
        return own
    base = env("MCP_BASE") or ("https://" + public_host() if public_host() else None)
    return base + "/" + mount if base else None


def mail_mount():
    """The MCP server a mail watch reads through, from WATCHWIRE_MAIL_MCP. It must serve mail_search and mail_list."""
    return (env("MAIL_MCP") or "").strip() or "az-teams-mcp"


def mcp_bearers():
    """MCP server name -> the bearer it takes, for servers that do not take the admin bearer: the secret
    WATCHWIRE_MCP_BEARERS (name=bearer, comma-separated) and the WATCHWIRE_MCP_BEARER.<name> secret files.
    Raises ValueError, without echoing a value, on a malformed entry or a server named twice."""
    pairs = [tuple(part.strip() for part in item.partition("="))
             for item in (secret("MCP_BEARERS") or "").split(",") if item.strip()]
    pairs += [(name, "=", value) for name, value in _mcp_bearer_files.items()]
    bearers = {}
    for name, sep, value in pairs:
        if (not sep or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or name in bearers
                or not re.fullmatch(r"[!-~]+", value)):
            raise ValueError(_MCP_BEARERS_REFUSAL)
        bearers[name] = value
    return bearers


def probe_hosts():
    """The lower-case hosts an http_probe watch may reach. Unset or blank allows none."""
    items = (host.strip().lower() for host in (env("PROBE_HOSTS") or "").split(","))
    return frozenset(host for host in items if host)


def agent_tag_openings():
    """The bracketed openings that mark an agent's chat post besides a hyphenated tag, from WATCHWIRE_AGENT_TAGS."""
    items = (tag.strip() for tag in (env("AGENT_TAGS") or "").split(","))
    return tuple("[%s]" % tag for tag in items if tag)


def probe_auth_host():
    """The one lower-case host an http_probe basic auth credential may reach, or None when unset or blank."""
    value = (env("PROBE_AUTH_HOST") or "").strip().lower()
    return value or None


def probe_basic_auth():
    """The user:password an http_probe watch with auth basic sends to an allowed host, or None."""
    value = (secret("PROBE_BASIC_AUTH") or "").strip()
    return value or None


def whisper_services_dir():
    value = env("WHISPER_SERVICES")
    if value:
        return os.path.expanduser(value)
    return os.path.join(isaac_root(), "routing", "node-whisper-mcp", "services")


_switch = None


def setup_logging(switch=None):
    """The one logging setup of the server, called once at start. Lines go to stderr only.

    The level starts from WATCHWIRE_LOG_LEVEL and the switch file (WATCHWIRE_LOG_SWITCH, default
    ~/.config/log-switch/watchwire-mcp) moves it while the server runs. Root handlers the SDK installed on
    import are removed first, since their lines carry no time, level or pid; a test runner's stay.
    """
    global _configured, _switch
    if _configured:
        return
    level_name = env("LOG_LEVEL", "INFO").upper()
    if level_name not in log_switch.ALLOWED:
        raise ValueError("WATCHWIRE_LOG_LEVEL names an unknown logging level: %r" % level_name)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if not type(handler).__module__.startswith("_pytest"):
            root.removeHandler(handler)
    default_path = os.path.join(os.path.expanduser("~"), ".config", "log-switch", "watchwire-mcp")
    _switch = switch or log_switch.Switch("WATCHWIRE", path=env("LOG_SWITCH", default_path),
                                          package="watchwire_mcp")
    _switch.start()
    _configured = True


def check_log_switch():
    """Applies a level flip in the switch file. Called on each tool call and each poller tick."""
    if _switch is not None:
        _switch.check()
