import logging
import os
import re
import subprocess
import time

import pytest

from watchwire_mcp import checks as c


def exact(text):
    return "^" + re.escape(text) + "$"


TMUX = {"name": "build", "kind": "tmux_session", "session": "build"}
PROC = {"name": "java", "kind": "process", "match": "java"}
BEAT = {"name": "sync", "kind": "heartbeat_file", "path": "~/sync.beat", "max_age": 90}
LOG = {"name": "err", "kind": "log_match", "path": "~/app.log", "regex": "ERROR|FATAL"}
CHG = {"name": "drop", "kind": "changed", "path": "~/drop/*.json"}


def test_menu_is_the_eight_kinds_and_the_limits():
    assert c.KINDS == {"tmux_session": ("session",), "process": ("match",),
                       "heartbeat_file": ("path", "max_age"), "log_match": ("path", "regex"),
                       "changed": ("path",), "probe": ("probe",),
                       "json_above": ("path", "key", "value"),
                       "json_value": ("path", "select", "op")}
    assert c.NAME_RE == r"[A-Za-z0-9._:-]{1,64}"
    assert c.MAX_CHECKS == 128


def test_valid_checks_pass():
    for check in (TMUX, PROC, BEAT, LOG, CHG):
        c.validate_check(check)


def test_log_match_regex_must_compile_and_is_never_echoed():
    with pytest.raises(ValueError, match=exact("check err regex does not compile")) as info:
        c.validate_check(dict(LOG, regex="(unclosed"))
    assert "unclosed" not in str(info.value)


def test_log_match_path_and_changed_path_follow_the_tilde_rule():
    for kind_check in (LOG, CHG):
        with pytest.raises(ValueError, match="path must start with ~/ and have no .. segment"):
            c.validate_check(dict(kind_check, path="/var/log/app.log"))
        with pytest.raises(ValueError, match="have no .. segment"):
            c.validate_check(dict(kind_check, path="~/a/../b"))


def test_changed_path_may_hold_glob_characters():
    c.validate_check(dict(CHG, path="~/drop/[ab]?*.json"))


def test_changed_one_wildcard_part_is_accepted():
    c.validate_check(dict(CHG, path="~/drop/*.json"))


def test_changed_two_wildcard_parts_are_accepted():
    c.validate_check(dict(CHG, path="~/a/*/*.json"))


def test_changed_one_part_with_three_glob_chars_is_accepted():
    c.validate_check(dict(CHG, path="~/drop/[ab]?*.json"))


def test_changed_three_wildcard_parts_are_refused():
    with pytest.raises(ValueError, match=exact("check drop path has more than 2 wildcard parts")):
        c.validate_check(dict(CHG, path="~/*/*/*.json"))


def test_changed_three_wildcard_parts_mixed_chars_are_refused():
    with pytest.raises(ValueError, match=exact("check drop path has more than 2 wildcard parts")):
        c.validate_check(dict(CHG, path="~/a/?/b/[x]/c/*"))


def test_changed_double_star_part_is_refused():
    with pytest.raises(ValueError, match=exact("check drop path may not use **")):
        c.validate_check(dict(CHG, path="~/a/**/b.json"))


def test_changed_double_star_inside_a_part_is_refused():
    with pytest.raises(ValueError, match=exact("check drop path may not use **")):
        c.validate_check(dict(CHG, path="~/a/x**.json"))


def test_changed_double_star_is_reported_before_the_count():
    with pytest.raises(ValueError, match=exact("check drop path may not use **")):
        c.validate_check(dict(CHG, path="~/**/*/*"))


def test_log_match_wildcard_count_is_not_capped():
    c.validate_check(dict(LOG, path="~/*/*/*.log"))


def test_changed_refuses_a_regex_key():
    with pytest.raises(ValueError, match=exact("check drop has unknown key: regex")):
        c.validate_check(dict(CHG, regex="x"))


def test_check_must_be_an_object():
    with pytest.raises(ValueError, match=exact("check must be a JSON object")):
        c.validate_check(["java"])


def test_missing_name_or_kind_is_refused():
    with pytest.raises(ValueError, match="check missing key: name or kind"):
        c.validate_check({"kind": "process", "match": "java"})
    with pytest.raises(ValueError, match="check missing key: name or kind"):
        c.validate_check({"name": "java", "match": "java"})


def test_bad_name_is_refused():
    for bad in ("", "has space", "x" * 65, 7, None):
        with pytest.raises(ValueError, match="check name is invalid"):
            c.validate_check(dict(PROC, name=bad))


def test_unknown_kind_is_refused():
    with pytest.raises(ValueError, match=exact("unknown check kind: docker")):
        c.validate_check({"name": "x", "kind": "docker", "match": "x"})


def test_missing_field_is_refused():
    with pytest.raises(ValueError, match=exact("check java missing key: match")):
        c.validate_check({"name": "java", "kind": "process"})
    with pytest.raises(ValueError, match=exact("check sync missing key: max_age")):
        c.validate_check({"name": "sync", "kind": "heartbeat_file", "path": "~/s"})


def test_unknown_key_is_refused():
    with pytest.raises(ValueError, match=exact("check java has unknown key: extra")):
        c.validate_check(dict(PROC, extra="x"))


def test_string_fields_must_be_non_empty_strings():
    for bad in ("", 5, None, ["java"]):
        with pytest.raises(ValueError, match="must be a non-empty string"):
            c.validate_check(dict(PROC, match=bad))
        with pytest.raises(ValueError, match="must be a non-empty string"):
            c.validate_check(dict(TMUX, session=bad))


def test_heartbeat_path_must_start_with_tilde_slash():
    for bad in ("/tmp/sync.beat", "sync.beat", "~sync.beat", "~"):
        with pytest.raises(ValueError, match="path must start with ~/ and have no .. segment"):
            c.validate_check(dict(BEAT, path=bad))


def test_heartbeat_path_must_have_no_dotdot_segment():
    with pytest.raises(ValueError, match="have no .. segment"):
        c.validate_check(dict(BEAT, path="~/a/../b"))
    with pytest.raises(ValueError, match="have no .. segment"):
        c.validate_check(dict(BEAT, path="~/.."))


def test_heartbeat_path_allows_dots_inside_a_segment():
    c.validate_check(dict(BEAT, path="~/a..b/sync.beat"))


def test_max_age_must_be_positive_number():
    for bad in (0, -1, "90", None, 0.0, float("inf"), float("-inf"), float("nan")):
        with pytest.raises(ValueError, match="max_age must be a positive number"):
            c.validate_check(dict(BEAT, max_age=bad))


def test_max_age_rejects_bool():
    with pytest.raises(ValueError, match="max_age must be a positive number"):
        c.validate_check(dict(BEAT, max_age=True))


def test_max_age_accepts_float():
    c.validate_check(dict(BEAT, max_age=2.5))


def test_validate_checks_accepts_a_list():
    c.validate_checks([TMUX, PROC, BEAT])


def test_validate_checks_refuses_empty_or_non_list():
    for bad in ([], "java", None, {"name": "java"}):
        with pytest.raises(ValueError, match=exact("checks must be a non-empty list")):
            c.validate_checks(bad)


def test_validate_checks_refuses_more_than_128():
    many = [{"name": "p%d" % i, "kind": "process", "match": "p"} for i in range(129)]
    with pytest.raises(ValueError, match=exact("checks holds more than 128 names")):
        c.validate_checks(many)


def test_validate_checks_accepts_exactly_128():
    c.validate_checks([{"name": "p%d" % i, "kind": "process", "match": "p"} for i in range(128)])


def test_validate_checks_refuses_duplicate_names():
    with pytest.raises(ValueError, match=exact("check names must be unique")):
        c.validate_checks([PROC, dict(PROC, match="other")])


def test_validate_checks_names_the_first_bad_check():
    with pytest.raises(ValueError, match="unknown check kind: docker"):
        c.validate_checks([PROC, {"name": "x", "kind": "docker"}])


def test_definition_ignores_the_name():
    assert c.definition(PROC) == {"kind": "process", "match": "java"}
    assert c.definition(dict(PROC, name="other")) == c.definition(PROC)


def test_definition_separates_different_fields():
    assert c.definition(PROC) != c.definition(dict(PROC, match="python"))


COMPLEX_REGEX = [
    ("(a+)+$", "nested-plus"),
    ("(x*)*y", "nested-star"),
    ("(a{2,})*", "nested-bounded-in-unbounded"),
    (r"(\w+)\1", "backreference"),
    ("(?P<g>a)(?P=g)", "named-backreference"),
    ("a" * 257, "over-256-characters"),
]
SIMPLE_REGEX = [
    ("ERROR|FATAL", "alternation"),
    ("^ok", "anchor"),
    (r"\d+", "single-repeat"),
    ("(ab)+", "group-repeat"),
    ("a{1,3}b*", "sibling-repeats"),
    ("(a?)+", "optional-inside-repeat"),
]


@pytest.mark.parametrize("pattern", [p for p, _ in COMPLEX_REGEX], ids=[i for _, i in COMPLEX_REGEX])
def test_regex_too_complex_refuses(pattern):
    assert c.regex_too_complex(pattern) is True


@pytest.mark.parametrize("pattern", [p for p, _ in SIMPLE_REGEX], ids=[i for _, i in SIMPLE_REGEX])
def test_regex_too_complex_passes(pattern):
    assert c.regex_too_complex(pattern) is False


def test_validate_check_refuses_a_complex_log_regex():
    with pytest.raises(ValueError) as exc:
        c.validate_check({"name": "err", "kind": "log_match", "path": "~/app.log",
                          "regex": "(a+)+$"})
    assert str(exc.value) == "check err regex is too complex"


def test_bounded_search_returns_the_group_when_there_is_one():
    assert c.bounded_search(r"ERR(\d+)", "x ERR42 y") == (True, "42")


def test_bounded_search_returns_the_whole_match_without_a_group():
    assert c.bounded_search("ERR", "x ERR y") == (True, "ERR")


def test_bounded_search_matches_when_the_group_did_not_take_part():
    assert c.bounded_search("(a)?b", "b") == (True, None)


def test_bounded_search_no_match_is_false():
    assert c.bounded_search("zzz", "abc") == (False, None)


def test_bounded_search_bad_pattern_warns_once_without_the_pattern(caplog):
    caplog.set_level(logging.WARNING)
    assert c.bounded_search("(unclosed", "abc") == (False, None)
    assert [r.getMessage() for r in caplog.records] == ["owner regex search failed"]


def test_bounded_search_timeout_warns_once_and_names_neither_pattern_nor_text(caplog):
    caplog.set_level(logging.WARNING)
    text = "a" * 40 + "!"
    started = time.monotonic()
    assert c.bounded_search("(a|a)*$", text, timeout=0.2) == (False, None)
    assert time.monotonic() - started < 2
    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["owner regex timed out after 0.2 s"]
    assert "(a|a)*$" not in messages[0] and text not in messages[0]


def _oserror(argv, **kwargs):
    raise OSError("no interpreter")


def _nonzero(argv, **kwargs):
    return subprocess.CompletedProcess(argv, 1, stdout='[true, "x"]', stderr="")


def _bad_json(argv, **kwargs):
    return subprocess.CompletedProcess(argv, 0, stdout="not json", stderr="")


@pytest.mark.parametrize("fake", [
    pytest.param(_oserror, id="oserror"),
    pytest.param(_nonzero, id="nonzero-exit"),
    pytest.param(_bad_json, id="bad-json"),
])
def test_bounded_search_each_failure_branch_warns_once(monkeypatch, caplog, fake):
    monkeypatch.setattr(c.subprocess, "run", fake)
    caplog.set_level(logging.WARNING)
    assert c.bounded_search("x", "y") == (False, None)
    assert [r.getMessage() for r in caplog.records] == ["owner regex search failed"]


def test_child_runs_isolated_with_an_empty_env(monkeypatch):
    seen = {}

    def fake(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, stdout="[false, null]", stderr="")

    monkeypatch.setattr(c.subprocess, "run", fake)
    assert c.bounded_search("x", "y") == (False, None)
    assert "-I" in seen["argv"]
    assert seen["kwargs"]["env"] == {}


def _with_path(kind, path):
    base = {"heartbeat_file": BEAT, "log_match": LOG, "changed": CHG}[kind]
    return dict(base, path=path)


PROTECTED_PATHS = [
    ("~/.claude.json", "claude-json"),
    ("~/.vault-token", "vault-token"),
    ("~/.azure/x", "azure"),
    ("~/.password-store/x", "password-store"),
    ("~/.cargo/credentials.toml", "cargo"),
    ("~/.my.cnf", "my-cnf"),
    ("~/prod.env", "suffix-env"),
    ("~/.claude/notes.txt", "dir"),
    ("~/ai/.aws/creds", "dir-nested"),
    ("~/.SSH/x", "dir-case"),
    ("~/.syn*/monitor.log", "dot-glob-star"),
    ("~/.x?/y", "dot-glob-question"),
    ("~/.[ab]/y", "dot-glob-bracket"),
    ("~/keys/master.KEY", "suffix-key"),
    ("~/cert.pem", "suffix-pem"),
    ("~/x.p12", "suffix-p12"),
    ("~/x.pfx", "suffix-pfx"),
    ("~/data/secrets.vault", "suffix-vault"),
    ("~/home/id_ed25519", "id-prefix"),
    ("~/x/.netrc", "netrc"),
    ("~/.config/app/token", "dir-config"),
    ("~/Library/Keychains/login.keychain-db", "keychain-dir"),
    ("~/library/KEYCHAINS/x", "keychain-dir-case"),
    ("~/app/.env", "env-file"),
    ("~/app/.env.local", "env-prefix"),
    ("~/x/shell_history", "history-suffix"),
    ("~/x/.bash_history", "dot-history"),
    ("~/.git-credentials", "git-credentials"),
    ("~/.npmrc", "npmrc"),
    ("~/.zhistory", "zhistory"),
    ("~/x/credentials.json", "credentials-json"),
    ("~/work/.credentials.json", "dot-credentials-json"),
    ("~/.swap-backup/sessions/1-x/.Credentials.JSON", "dot-credentials-json-nested-case"),
    ("~/.swap-backup/configs/.claude-config-1-test@example.com.json", "account-config-copy"),
    ("~/.pypirc", "pypirc"),
    ("~/.pgpass", "pgpass"),
]


@pytest.mark.parametrize("kind", ["heartbeat_file", "log_match", "changed"])
@pytest.mark.parametrize("path", [p for p, _ in PROTECTED_PATHS], ids=[i for _, i in PROTECTED_PATHS])
def test_protected_path_is_refused_for_every_path_kind(kind, path):
    with pytest.raises(ValueError) as info:
        c.validate_check(_with_path(kind, path))
    assert str(info.value).endswith("path reads a protected location")
    assert "~/" not in str(info.value)


CREDENTIAL_FILES = ["~/work/.credentials.json", "~/.swap-backup/sessions/1-x/.credentials.json",
                    "~/.swap-backup/configs/.claude-config-1-test@example.com.json"]
JSON_KINDS = {"json_value": {"select": "a", "op": "present"},
              "json_above": {"key": "seconds", "value": 5}}


@pytest.mark.parametrize("kind", list(JSON_KINDS))
@pytest.mark.parametrize("path", CREDENTIAL_FILES)
def test_a_credential_file_is_refused_for_the_json_kinds(kind, path):
    with pytest.raises(ValueError, match="path reads a protected location"):
        c.validate_check(dict(JSON_KINDS[kind], name="n", kind=kind, path=path))


@pytest.mark.parametrize("path", CREDENTIAL_FILES)
def test_a_credential_file_is_protected_at_read_time(path, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert c.real_path_protected(path) is True


def test_a_usage_cache_beside_the_credential_files_stays_readable(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = "~/.swap-backup/cache/usage.json"
    assert c._protected(path) is False and c.real_path_protected(path) is False
    c.validate_check(_with_path("heartbeat_file", path))


def test_protected_refusal_never_echoes_the_path():
    with pytest.raises(ValueError) as info:
        c.validate_check(dict(BEAT, path="~/.claude/secret-name.key"))
    assert str(info.value) == "check sync path reads a protected location"


@pytest.mark.parametrize("kind", ["heartbeat_file", "log_match", "changed"])
@pytest.mark.parametrize("path", ["~/.agent-a/monitor.log", "~/ai/workers/_shared/job-9/*",
                                  "~/ai/workers/job-20/models3d/x/full_gate.log"])
def test_ordinary_paths_stay_accepted(kind, path):
    c.validate_check(_with_path(kind, path))


KB_ALLOWED = ["~/.claude/kb-store/knowledge/topic.md", "~/.claude/kb-store-node-a/knowledge/topic.md",
              "~/.CLAUDE/KB-Store/knowledge/topic.md"]
KB_REFUSED = ["~/.claude/kb-store", "~/.claude/kb-store/", "~/.claude/kb-store/knowledge",
              "~/.claude/kb-store/knowledge/", "~/.claude/kb-store/knowledge/*.md", "~/.claude/kb-store/knowledge/topic?.md",
              "~/.claude/kb-store/knowledge/[a]x.md", "~/.claude/kb-store/*/topic.md", "~/.claude/kb-store/knowledge/sub/topic.md",
              "~/.claude/kb-store/knowledge/.hidden.md", "~/.claude/kb-store/knowledge/x-tracker.md",
              "~/.claude/kb-store/knowledge/X-TRACKER.md", "~/.claude/kb-store/.git/config", "~/.claude/kb-store/index.db",
              "~/.claude/kb-store/memory/x.md", "~/.claude/kb-store-/knowledge/t.md", "~/.claude/kb-store-a/b/knowledge/t.md",
              "~/.claude/kb-store-*/knowledge/t.md", "~/.claude/kb-storex/knowledge/t.md", "~/.claude/notes/kb-store/knowledge/t.md",
              "~/ai/.claude/kb-store/knowledge/t.md", "~/.claude/kb-store/knowledge/x.key", "~/.claude/kb-store/knowledge/.env",
              "~/.claude/kb-store/[.]git/config", "~/.claude/kb-store/?git/config", "~/.claude/secrets.vault",
              "~/.claude/notes.txt", "~/.claude/kb-store/knowledge/sub", "~/.claude/kb-store/knowledge/topic.txt"]


@pytest.mark.parametrize("path", KB_ALLOWED)
def test_kb_topic_file_is_accepted_for_changed(path):
    c.validate_check(_with_path("changed", path))


@pytest.mark.parametrize("kind", ["heartbeat_file", "log_match"])
@pytest.mark.parametrize("path", KB_ALLOWED)
def test_kb_topic_file_is_refused_for_log_match_and_heartbeat(kind, path):
    with pytest.raises(ValueError) as info:
        c.validate_check(_with_path(kind, path))
    assert str(info.value).endswith("path reads a protected location")


@pytest.mark.parametrize("kind", ["heartbeat_file", "log_match", "changed"])
@pytest.mark.parametrize("path", KB_REFUSED)
def test_kb_store_refused_list_is_refused_for_every_kind(kind, path):
    with pytest.raises(ValueError) as info:
        c.validate_check(_with_path(kind, path))
    assert str(info.value).endswith("path reads a protected location")


def test_kb_topic_file_predicate_matches_the_allowed_and_refused_lists():
    for path in KB_ALLOWED:
        assert c.kb_topic_file(path) is True
    for path in KB_REFUSED:
        if path.endswith(".key"):
            # topic-shaped name; refused by the protected-suffix check, not by kb_topic_file
            assert c._protected(path) is True
        else:
            assert c.kb_topic_file(path) is False


def test_a_probe_check_with_a_valid_name_passes():
    c.validate_check({"name": "up", "kind": "probe", "probe": "uptime-over-15m"})


def test_a_probe_name_with_a_bad_character_is_refused():
    with pytest.raises(ValueError, match="check up probe must match"):
        c.validate_check({"name": "up", "kind": "probe", "probe": "up time"})


def test_a_probe_check_refuses_an_extra_key():
    with pytest.raises(ValueError, match="unknown key"):
        c.validate_check({"name": "up", "kind": "probe", "probe": "up", "argv": ["/bin/true"]})


def test_a_probe_name_of_64_characters_passes_and_65_is_refused():
    c.validate_check({"name": "up", "kind": "probe", "probe": "a" * 64})
    with pytest.raises(ValueError, match="probe must match"):
        c.validate_check({"name": "up", "kind": "probe", "probe": "a" * 65})


def test_the_default_regex_limit_is_read_at_call_time(monkeypatch):
    """A limit bound when the module loads could not be changed by a setting or a test."""
    seen = []

    def run(argv, **kwargs):
        seen.append(kwargs["timeout"])
        raise c.subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(c.subprocess, "run", run)
    monkeypatch.setattr(c, "REGEX_TIMEOUT", 7.5)
    assert c.bounded_search("x", "y") == (False, None)
    assert c.bounded_search("x", "y", timeout=0.3) == (False, None)
    assert seen == [7.5, 0.3]


def test_the_service_limit_for_a_regex_is_two_seconds():
    # Read in a fresh interpreter. A reload here would give this process a second bounded_search, while the
    # pusher and two adapters keep the first by name, and a fixture that patches one would miss the other.
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run([sys.executable, "-c", "from watchwire_mcp import checks; print(checks.REGEX_TIMEOUT)"],
                         cwd=root, capture_output=True, text=True, check=True).stdout
    assert out.strip() == "2.0"


EXPECTED_SWAPS = {"test_engine.py": 4, "test_mcpcall_bearer.py": 1, "test_sdk_port.py": 1, "test_server.py": 7,
                  "test_skill.py": 1}


def _test_files_matching(pattern):
    here = os.path.dirname(os.path.abspath(__file__))
    found = {}
    for name in sorted(os.listdir(here)):
        if name.endswith(".py"):
            count = len(re.findall(pattern, open(os.path.join(here, name), encoding="utf-8").read()))
            if count:
                found[name] = count
    return found


def test_no_test_reloads_a_module_that_others_import_names_from():
    # Every test file in this directory is read, this one too: it once held the defect. Only a call by
    # the name reload is seen. A renamed import of it is not.
    found = _test_files_matching(r"\breload\(")
    # test_config.py reloads config inside one fixture, which puts every original object back afterwards.
    assert found == {"test_config.py": 1}, found


def test_every_place_a_test_swaps_or_drops_a_loaded_module_is_listed():
    # Dropping a module and importing it again makes second objects, the same as a reload. This cannot tell
    # a safe swap from an unsafe one, so it lists the sites it can see: a new one fails here and is read by
    # a person. It is a tripwire for the common spellings, not a proof that no test swaps a module.
    # Seen: pop, del, item assignment with a plain key, and monkeypatch setitem or delitem.
    # Not seen: the module table under another name, clear, update, setdefault, popitem, mock.patch.dict,
    # a key that itself holds a bracket, a tuple assignment, a loader's exec_module, a test file in a
    # subdirectory, and a swap that replaces a listed site and keeps the count.
    table = r"sys\.modules"
    forms = [table + r"\.pop\b", r"\bdel\s+" + table, table + r"\[[^\]\n]+\]\s*=(?!=)",
             r"\b(?:set|del)item\(\s*" + table]
    found = _test_files_matching("|".join(forms))
    # test_engine.py adds and removes its own fake adapters. test_mcpcall_bearer.py drops vault_secrets, which
    # this package imports only inside functions. test_sdk_port.py does it in a child process. test_server.py
    # and test_skill.py use monkeypatch, which puts the entry back.
    assert found == EXPECTED_SWAPS, found


def test_the_pusher_and_the_adapters_hold_the_one_bounded_search():
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pusher"))
    import watch_push
    from watchwire_mcp import checks, watch
    from watchwire_mcp.adapters import http_probe
    assert watch_push.bounded_search is checks.bounded_search
    assert watch.bounded_search is checks.bounded_search
    assert http_probe.bounded_search is checks.bounded_search


# The path refusal holds for what the disk resolves, not for what was typed.

LONG_S, KELVIN = "\u017f", "\u212a"
LOOK_ALIKES = [f"~/work/.credential{LONG_S}.j{LONG_S}on", f"~/.{LONG_S}sh/config", f"~/.{LONG_S}{LONG_S}h/config",
               f"~/.aw{LONG_S}/credentials", f"~/.{KELVIN}ube/config", f"~/keys/server.{KELVIN}ey",
               f"~/x/.claude.j{LONG_S}on", f"~/.pa{LONG_S}{LONG_S}word-store/x", "~/.\uff53\uff53\uff48/config",
               "~/.s\u200dsh/config", f"~/x/{LONG_S}hell_hi{LONG_S}tory", "~/x/\uff0esecret*/y",
               f"~/Library/{KELVIN}eychains/login.keychain-db", f"~/Library/{KELVIN}eychains/x", f"~/Library/Keychain{LONG_S}/x", "~/\uff2cibrary/Keychains/x", f"~/x/id_r{LONG_S}a", "~/app/prod.\uff25NV",
               f"~/x/.netrc.{LONG_S}ave", f"~/x/{KELVIN}ey.{KELVIN}ey"]
COPIES = ["~/work/.credentials.json.bak", "~/work/.credentials.json.tmp", "~/work/.claude.json.backup",
          "~/x/credentials.json~", "~/x/.netrc.orig", "~/x/.netrc~", "~/keys/server.key.old", "~/keys/server.key~",
          "~/cert.pem.bak", "~/app/prod.env.bak", "~/x/.zsh_history.bak", "~/x/zsh_history.old", "~/x/.npmrc.save",
          "~/x/store.vault.1", "~/x/.git-credentials.old"]
SLASHED = ["~/work/.credentials.json/", "~/work/.credentials.json/.", "~/work/.credentials.json//", "~/x/id_rsa/./",
           "~/keys/server.key/"]
PLAIN = ["~/logs/keyboard.log", "~/work/key.txt", "~/work/vault.log", "~/work/monkey.json", "~/notes/environment.md",
         "~/logs/history.log", "~/data/shell_history_report.txt", "~/work/pem.txt", "~/work/app.keys.json",
         "~/work/envoy.yaml", "~/work/credential-notes.txt", "~/work/r\u00e9sum\u00e9.txt"]


@pytest.mark.parametrize("text,folded", [(f".{LONG_S}SH", ".ssh"), (f"{KELVIN}EY", "key"), ("s\u200dsh", "ssh"),
                                         ("\uff53\uff53\uff48", "ssh"), ("Stra\u00dfe", "strasse"), ("plain", "plain"),
                                         ("\u2133\u210b", "mh"), ("\u01f0", "\u01f0"), ("J\u030c", "\u01f0")])
def test_fold_reads_a_name_as_a_disk_that_ignores_case_and_letter_forms_does(text, folded):
    assert c._fold(text) == folded


@pytest.mark.parametrize("kind", ["heartbeat_file", "log_match", "changed"])
@pytest.mark.parametrize("path", LOOK_ALIKES + COPIES + SLASHED)
def test_a_look_alike_a_copy_and_a_trailing_slash_are_refused_when_a_watch_is_added(kind, path):
    assert c._protected(path) is True
    with pytest.raises(ValueError, match="path reads a protected location"):
        c.validate_check(_with_path(kind, path))


@pytest.mark.parametrize("path", LOOK_ALIKES + COPIES + SLASHED)
def test_a_look_alike_a_copy_and_a_trailing_slash_are_refused_when_a_file_is_read(path, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert c.real_path_protected(path) is True


@pytest.mark.parametrize("path", PLAIN)
def test_a_name_that_only_resembles_a_protected_one_stays_watchable(path, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert c._protected(path) is False and c.real_path_protected(path) is False
    c.validate_check(_with_path("heartbeat_file", path))


def test_a_path_of_no_parts_is_not_a_protected_name():
    assert c._protected("~/") is False and c._protected("~/./") is False


def planted_home(tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "config").write_text("PLANTED-FAKE-SSH")
    (home / "work").mkdir()
    (home / "work" / ".credentials.json").write_text("PLANTED-FAKE-VALUE")
    (home / "work" / "notes.txt").write_text("plain")
    return home


def test_the_disk_and_not_the_fold_table_decides_what_a_spelling_names(tmp_path, monkeypatch):
    """On a disk that opens `.ssh` under the long s, with a fold table that does not know that letter."""
    home = planted_home(tmp_path)
    if not (home / f".{LONG_S}sh" / "config").exists():
        pytest.skip("this disk does not fold the long s")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(c, "_fold", str.lower)
    assert c._protected(f"~/.{LONG_S}sh/config") is False, "the fold table must be blind for this proof"
    assert c.real_path_protected(f"~/.{LONG_S}sh/config") is True
    assert c.real_path_protected(f"~/work/.credential{LONG_S}.j{LONG_S}on") is True
    assert c.real_path_protected("~/work/notes.txt") is False


SECOND = "s\u00e9cond"  # a spelling no fold table maps to a protected name


def second_spelling(monkeypatch, word, stored):
    """Any disk: make lstat open STORED under the spelling WORD, as a disk that folds names does."""
    real = os.lstat
    monkeypatch.setattr(c.os, "lstat", lambda path, **kw: real(str(path).replace(word, stored), **kw))


def test_stored_names_are_the_spellings_the_listing_holds_for_the_same_entry(tmp_path, monkeypatch):
    (tmp_path / ".ssh").mkdir()
    (tmp_path / "\u00f6ther").mkdir()
    second_spelling(monkeypatch, SECOND, ".ssh")
    assert c._stored_names(str(tmp_path), SECOND) == [".ssh"]
    assert c._stored_names(str(tmp_path), "\u00f6ther") == ["\u00f6ther"]
    assert c._stored_names(str(tmp_path), "\u00e4bsent") == ["\u00e4bsent"]
    assert c._stored_names(str(tmp_path / "nowhere"), "\u00e4") == ["\u00e4"]


def test_a_part_is_judged_as_the_disk_stores_it_on_any_disk(tmp_path, monkeypatch):
    home = planted_home(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    second_spelling(monkeypatch, SECOND, ".ssh")
    assert c._protected(f"~/{SECOND}/config") is False
    assert c.real_path_protected(f"~/{SECOND}/config") is True
    assert c.real_path_protected(f"~/work/{SECOND}") is False, "nothing is stored under that spelling there"


def test_a_typed_spelling_is_judged_too_whatever_the_disk_stores_it_as(tmp_path, monkeypatch):
    home = planted_home(tmp_path)
    (home / "plain").mkdir()
    monkeypatch.setenv("HOME", str(home))
    second_spelling(monkeypatch, f".{LONG_S}sh", "plain")
    assert c._stored_names(str(home), f".{LONG_S}sh") == ["plain"]
    assert c.real_path_protected(f"~/.{LONG_S}sh/x") is True


def test_every_name_a_file_is_stored_under_is_judged(tmp_path, monkeypatch):
    home = planted_home(tmp_path)
    (home / "work" / "a-first.txt").write_text("x")
    os.link(home / "work" / "a-first.txt", home / "work" / "notes.key")
    monkeypatch.setenv("HOME", str(home))
    second_spelling(monkeypatch, SECOND, "notes.key")
    assert c._stored_names(str(home / "work"), SECOND) == ["a-first.txt", "notes.key"]
    assert c.real_path_protected(f"~/work/{SECOND}") is True


def test_a_plain_ascii_path_reads_no_folder_listing(tmp_path, monkeypatch):
    home = planted_home(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    listed = []
    real = os.scandir
    monkeypatch.setattr(c.os, "scandir", lambda path: listed.append(path) or real(path))
    assert c.real_path_protected("~/work/notes.txt") is False
    assert c.real_path_protected("~/.SSH/config") is True
    assert listed == []
    (home / "work" / SECOND).write_text("x")
    assert c.real_path_protected(f"~/work/{SECOND}") is False
    assert listed == [os.path.join(os.path.realpath(home), "work")]


def test_below_home_asks_the_disk_which_ancestor_is_home(monkeypatch):
    monkeypatch.setattr(c.os.path, "samefile", lambda a, b: a.lower() == b.lower())
    assert c._below_home("/X/HOME/a/b", "/x/home") == ["a", "b"]
    assert c._below_home("/x/elsewhere/a", "/x/home") is None
    assert c._below_home("/x/home", "/x/home") is None


def other_paths_to(home):
    """Paths the disk resolves to HOME with no symlink in them: a case variant, and the macOS data volume."""
    return [path for path in (str(home).swapcase(), "/System/Volumes/Data" + str(home))
            if path != str(home) and os.path.isdir(path) and os.path.samefile(path, home)
            and os.path.realpath(path) != os.path.realpath(home)]


def test_a_link_to_a_second_spelling_of_home_is_still_under_home(tmp_path, monkeypatch):
    home = planted_home(tmp_path)
    others = other_paths_to(home)
    if not others:
        pytest.skip("this disk has no second spelling of a folder")
    monkeypatch.setenv("HOME", str(home))
    for number, other in enumerate(others):
        link = home / "work" / f"link-{number}"
        os.symlink(other + "/.ssh/config", link)
        assert c.real_path_protected(f"~/work/link-{number}") is True, other


def test_a_link_that_leaves_home_is_left_to_the_operating_system(tmp_path, monkeypatch):
    home = planted_home(tmp_path)
    outside = tmp_path / "outside.key"
    outside.write_text("x")
    os.symlink(outside, home / "work" / "out")
    os.symlink(home / ".ssh" / "config", home / "work" / "in")
    monkeypatch.setenv("HOME", str(home))
    assert c.real_path_protected("~/work/out") is False
    assert c.real_path_protected("~/work/in") is True


BAD_TEXT = ["a\x00b", "a\udc80b"]


@pytest.mark.parametrize("bad", BAD_TEXT)
@pytest.mark.parametrize("field,check", [
    ("session", lambda bad: dict(TMUX, session=bad)),
    ("match", lambda bad: dict(PROC, match=bad)),
    ("path", lambda bad: dict(CHG, path="~/" + bad)),
    ("regex", lambda bad: dict(LOG, regex=bad)),
    ("key", lambda bad: {"name": "n", "kind": "json_above", "path": "~/a", "key": bad, "value": 1}),
    ("where", lambda bad: {"name": "n", "kind": "json_above", "path": "~/a", "key": "k", "value": 1,
                           "where": {bad: 1}}),
    ("where", lambda bad: {"name": "n", "kind": "json_above", "path": "~/a", "key": "k", "value": 1,
                           "where": {"k": bad}}),
    ("select", lambda bad: {"name": "n", "kind": "json_value", "path": "~/a", "select": bad, "op": "present"}),
    ("value", lambda bad: {"name": "n", "kind": "json_value", "path": "~/a", "select": "a", "op": "equals",
                           "value": bad}),
])
def test_a_character_no_path_may_hold_is_refused(field, check, bad):
    item = check(bad)
    with pytest.raises(c.CheckRefused,
                       match=exact("check %s %s holds a character that is not allowed" % (item["name"], field))
                       ) as info:
        c.validate_check(item)
    assert info.value.code == "characters"
    with pytest.raises(ValueError, match="character that is not allowed"):
        c.validate_checks([item])


HUGE = 10 ** 400


@pytest.mark.parametrize("item", [
    dict(BEAT, max_age=HUGE),
    {"name": "n", "kind": "json_above", "path": "~/a", "key": "k", "value": HUGE},
    {"name": "n", "kind": "json_above", "path": "~/a", "key": "k", "value": -HUGE},
    {"name": "n", "kind": "json_above", "path": "~/a", "key": "k", "value": 1, "where": {"k": HUGE}},
    {"name": "n", "kind": "json_value", "path": "~/a", "select": "a", "op": "above", "value": HUGE},
    {"name": "n", "kind": "json_value", "path": "~/a", "select": "a", "op": "below", "value": HUGE},
    {"name": "n", "kind": "json_value", "path": "~/a", "select": "a", "op": "equals", "value": HUGE},
])
def test_a_number_too_big_for_a_float_is_refused_and_never_overflows(item):
    with pytest.raises(c.CheckRefused, match="must be"):
        c.validate_check(item)
    with pytest.raises(ValueError):
        c.validate_checks([item])


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_a_where_number_that_is_not_finite_is_refused(value):
    with pytest.raises(c.CheckRefused, match="where must be"):
        c.validate_check({"name": "n", "kind": "json_above", "path": "~/a", "key": "k", "value": 1,
                          "where": {"k": value}})


def test_a_regex_the_compiler_overflows_on_is_refused():
    with pytest.raises(c.CheckRefused, match=exact("check err regex does not compile")):
        c.validate_check(dict(LOG, regex="a{1,99999999999}"))


@pytest.mark.parametrize("item,code", [
    ("text", "shape"),
    ({"name": "n"}, "missing_key"),
    ({"name": "bad name", "kind": "process", "match": "x"}, "name"),
    (dict(PROC, kind="nope"), "kind"),
    ({"name": "n", "kind": "process"}, "missing_key"),
    (dict(PROC, extra=1), "unknown_key"),
    (dict(BEAT, max_age=0), "value"),
    (dict(PROC, match=""), "value"),
    (dict(CHG, path="/etc/x"), "path"),
    (dict(CHG, path="~/.ssh/x"), "path"),
    (dict(CHG, path="~/a/**"), "path"),
    (dict(LOG, regex="("), "regex"),
    (dict(LOG, regex="(a+)+"), "regex"),
    ({"name": "n", "kind": "json_above", "path": "~/a", "key": "k", "value": 1, "where": {}}, "where"),
    ({"name": "n", "kind": "json_value", "path": "~/a", "select": "a b", "op": "present"}, "select"),
    ({"name": "n", "kind": "json_value", "path": "~/a", "select": "a[*]", "op": "present"}, "select"),
])
def test_every_refusal_carries_a_code_from_the_closed_set(item, code):
    with pytest.raises(c.CheckRefused) as info:
        c.validate_check(item)
    assert info.value.code == code and code in c.REFUSAL_CODES


KEY_COPIES = [".id_rsa.swp", "old_id_rsa", "backup-id_ed25519.txt", "my-id_dsa", "x.id_ecdsa.y", "old_id_xmss",
              "_id_other", "..id_other", "Copy of id_rsa"]
FILE_COPIES = ["netrc.bak", "_netrc", "netrc", "git-credentials.old", "_npmrc", "old_netrc", "netrc 2",
               "prod.credentials.json"]
SUFFIX_COPIES = ["server.key_bak", "prod.env copy", "cert.pem-old", "site.p12 2", "a.pfx+1", "b.vault-x"]
FOLDER_COPIES = [".ssh.bak/key1", ".ssh-old/config", ".aws_backup/x", "credentials.old/y", ".kube.bak/config",
                  ".docker.old/config.json", ".kube-old2/config", "Copy of .kube/config", ".ssh~/a", ".docker~/x.log",
                  "x.ssh1-old.ssh/key", "ssh-old/x", "docker-backup/x.log", "old_config/x", "aws 2/x",
                  "Copy of claude/x", "ssh/x", "_gnupg/x", "password-store/x"]
PAIR_COPIES = [".claude-swap-backup.old/sequence.json", "claude-swap-backup/sequence.json",
               ".claude-swap-backup/sequence.json.bak", "Library.bak/Keychains/x", "Library/Keychains-old/x",
               "old library/keychains 2/x"]
KEYCHAIN_FILES = ["x/login.keychain", "x/login.keychain-db", "x/login.keychain-db.bak", "x/Login.Keychain-DB"]


@pytest.mark.parametrize("path", ["~/" + name for name in KEY_COPIES + FILE_COPIES + SUFFIX_COPIES + FOLDER_COPIES
                                  + PAIR_COPIES + KEYCHAIN_FILES])
def test_a_copy_of_a_protected_name_is_refused(path, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert c._protected(path) is True and c.real_path_protected(path) is True
    with pytest.raises(ValueError, match="path reads a protected location"):
        c.validate_check(_with_path("heartbeat_file", path))


@pytest.mark.parametrize("path", ["~/boto3.log", "~/netrcfile.txt", "~/gitconfigs.md", "~/notes.keyboard.txt",
                                  "~/app.environment.json", "~/.sshfs-notes/readme.txt", "~/.configs/app.log",
                                  "~/.gemrc"])
def test_a_longer_word_that_starts_like_a_protected_name_stays_watchable(path, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert c._protected(path) is False and c.real_path_protected(path) is False
    c.validate_check(_with_path("heartbeat_file", path))


@pytest.mark.parametrize("path", ["~/.claude-swap-backup/cache/usage.json", "~/.docker-desktop/log.txt",
                                  "~/boto.log", "~/netrc.log", "~/app.config/run.log", "~/dummy.cnf",
                                  "~/tmpnetrc", "~/backup/app/heartbeat", "~/Library/Logs/x.log", "~/keychain.md",
                                  "~/Library/old/Keychains.txt", "~/sequence.json",
                                  "~/app/sequence.json", "~/work/keychains/x.log"])
def test_a_name_with_no_copy_word_set_off_from_it_is_a_name_of_its_own(path, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert c._protected(path) is False and c.real_path_protected(path) is False
    c.validate_check(_with_path("heartbeat_file", path))


@pytest.mark.parametrize("path", ["~/config/x.log", "~/work/docker/x.log", "~/claude/x.log", "~/certs/x.log",
                                  "~/_config/x.log", "~/credentials-report/x.log", "~/docker-compose/x.log"])
def test_an_ordinary_folder_named_like_a_secret_one_with_no_dot_stays_watchable(path, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert c._protected(path) is False and c.real_path_protected(path) is False
    c.validate_check(_with_path("heartbeat_file", path))


@pytest.mark.parametrize("path", ["~/.claude-swap-backup/sequence.json", "~/.Claude-Swap-Backup/Sequence.json",
                                  "~/.claude-swap-backup/credentials/1.json"])
def test_the_account_list_of_the_switcher_is_refused(path, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert c._protected(path) is True and c.real_path_protected(path) is True
    with pytest.raises(ValueError, match="path reads a protected location"):
        c.validate_check(_with_path("heartbeat_file", path))


@pytest.mark.parametrize("error", [OSError(22, "bad"), ValueError("embedded null byte")])
@pytest.mark.parametrize("call", ["realpath", "samefile"])
def test_a_path_that_cannot_be_resolved_reads_as_protected(call, error, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    real = os.path.realpath

    def fail(*args, **kwargs):
        raise error

    if call == "realpath":
        monkeypatch.setattr(c.os.path, "realpath", lambda p, **kw: fail() if str(p).endswith("x.txt") else real(p))
    else:
        monkeypatch.setattr(c.os.path, "samefile", fail)
    assert c.real_path_protected("~/x.txt") is True
