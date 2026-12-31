import base64
import http.client
import urllib.error
import time
import urllib.request

import pytest

from watchwire_mcp import config, engine
from watchwire_mcp.adapters import http_probe as hp

HOST = "probe.example.test"
URL = "https://probe.example.test/status"
OTHER_URL = "https://other.example.test/status"
AUTH = "watch:secret-pass"
URL_TEXT = "probe url must be http or https with a host and no userinfo"
NEEDS_ONE = "probe target needs exactly one of json_path or pattern"
WHEN_TEXT = "probe when must be an object with op and value"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("WATCHWIRE_PROBE_HOSTS", raising=False)
    monkeypatch.delenv("WATCHWIRE_PROBE_BASIC_AUTH", raising=False)
    monkeypatch.delenv("WATCHWIRE_PROBE_AUTH_HOST", raising=False)


def allow(monkeypatch, hosts=HOST, auth=None):
    monkeypatch.setenv("WATCHWIRE_PROBE_HOSTS", hosts)
    if auth is not None:
        monkeypatch.setenv("WATCHWIRE_PROBE_BASIC_AUTH", auth)


def when(op="eq", value="finished"):
    return {"op": op, "value": value}


def tgt(**over):
    """The valid target with each key set to its value; None removes the key."""
    base = {"url": URL, "when": when(), "json_path": "state"}
    for key, value in over.items():
        if value is None:
            base.pop(key, None)
        else:
            base[key] = value
    return base


class Resp:
    def __init__(self, status, body=b""):
        self.status = status
        self._body = body

    def read(self, n=-1):
        return self._body[:n]

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, result=None, raises=None):
        self.result = result
        self.raises = raises
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.raises is not None:
            raise self.raises
        return self.result


def snap(reachable=True, holds=None, value=None, pred="eq finished"):
    return {"ref": URL, "reachable": reachable, "holds": holds, "value": value, "pred": pred,
            "closed": False}


# config

def test_probe_config_unset_blank_and_set(monkeypatch):
    assert config.probe_hosts() == frozenset() and config.probe_basic_auth() is None
    monkeypatch.setenv("WATCHWIRE_PROBE_HOSTS", "  , ,")
    monkeypatch.setenv("WATCHWIRE_PROBE_BASIC_AUTH", "   ")
    assert config.probe_hosts() == frozenset() and config.probe_basic_auth() is None
    monkeypatch.setenv("WATCHWIRE_PROBE_HOSTS", " A.Example.Test, ,b.test ")
    monkeypatch.setenv("WATCHWIRE_PROBE_BASIC_AUTH", " " + AUTH + " ")
    assert config.probe_hosts() == frozenset({"a.example.test", "b.test"})
    assert config.probe_basic_auth() == AUTH


# validate

REFUSALS = [
    (tgt(url=5), URL_TEXT),
    (tgt(url="ftp://probe.example.test/x"), URL_TEXT),
    (tgt(url="https://u:p@probe.example.test/x"), URL_TEXT),
    (tgt(url="https:///x"), URL_TEXT),
    (tgt(url=None), URL_TEXT),
    (tgt(pattern="x"), NEEDS_ONE),
    (tgt(json_path=None), NEEDS_ONE),
    (tgt(json_path=""), "probe json_path must be a non-empty string"),
    (tgt(json_path=3), "probe json_path must be a non-empty string"),
    (tgt(json_path=None, pattern="("), "probe pattern does not compile"),
    (tgt(when=None), WHEN_TEXT),
    (tgt(when="finished"), WHEN_TEXT),
    (tgt(when={"op": "eq"}), WHEN_TEXT),
    (tgt(when={"op": "eq", "value": "x", "extra": 1}), WHEN_TEXT),
    (tgt(when=when(op="contains")), "probe op must be eq, ne, lt, gt or matches"),
    (tgt(when=when(op="matches", value="(")), "probe when value does not compile"),
    (tgt(auth="bearer"), "probe auth must be basic"),
    (tgt(auth="basic"), "probe basic auth unavailable"),
]


@pytest.mark.parametrize("bad, text", REFUSALS)
def test_validate_refusals(monkeypatch, bad, text):
    allow(monkeypatch)
    with pytest.raises(ValueError) as exc:
        hp.validate(bad)
    assert str(exc.value) == text


def test_validate_refusal_never_echoes_basic_auth(monkeypatch):
    allow(monkeypatch, auth=AUTH)
    with pytest.raises(ValueError) as exc:
        hp.validate(tgt(auth="basic", when=when(op="contains")))
    assert "secret-pass" not in str(exc.value)


def test_validate_passes_for_allowed_host_any_case(monkeypatch):
    allow(monkeypatch, hosts="PROBE.example.test")
    hp.validate(tgt(url="https://Probe.Example.Test/status"))


def test_validate_unset_hosts_refuses_every_url():
    with pytest.raises(ValueError) as exc:
        hp.validate(tgt())
    assert str(exc.value) == "probe host not allowed: " + HOST


def test_validate_refuses_host_not_allowed(monkeypatch):
    allow(monkeypatch, hosts="other.example.test")
    with pytest.raises(ValueError) as exc:
        hp.validate(tgt())
    assert str(exc.value) == "probe host not allowed: " + HOST


# extract

def test_extract_json_path_indexes_lists():
    assert hp.extract('{"a": {"b": [{"c": 3}]}}', {"json_path": "a.b.0.c"}) == 3


def test_extract_json_path_missing_key_is_none():
    assert hp.extract('{"a": 1}', {"json_path": "a.b"}) is None


def test_extract_json_path_bad_json_is_none():
    assert hp.extract("not json", {"json_path": "a"}) is None


@pytest.mark.parametrize("body, path", [
    ('{"a": [1]}', "a.1"),       # index out of range
    ('{"a": [1]}', "a.5"),
    ('{"a": [1]}', "a.x"),       # non-digit segment on a list
    ('{"a": [1]}', "a.-1"),
    ('{"a": [1]}', "a."),        # empty segment
    ('{"a": 3}', "a.b"),         # segment into a scalar
    ('{"a": 3}', "a.b.c"),
    ('{"a": "text"}', "a.0"),
    ("3", "a"),                  # top-level scalar
])
def test_extract_json_path_guards_give_none(body, path):
    assert hp.extract(body, {"json_path": path}) is None


def test_extract_pattern_with_group_gives_group_one():
    assert hp.extract("state=done", {"pattern": r"state=(\w+)"}) == "done"


def test_extract_pattern_without_group_gives_group_zero():
    assert hp.extract("state=done", {"pattern": r"state=\w+"}) == "state=done"


def test_extract_pattern_no_match_is_none():
    assert hp.extract("nothing", {"pattern": r"state=(\w+)"}) is None


# holds

@pytest.mark.parametrize("value, want, expected", [
    (2.0, when("eq", 2), True),
    ("finished", when("eq", "finished"), True),
    ("a", when("ne", "b"), True),
    ("b", when("ne", "b"), False),
    (1, when("lt", 2), True),
    (3, when("gt", 2), True),
    ("abc", when("lt", "b"), False),
    ("order-42", when("matches", r"\d+"), True),
    ("order", when("matches", r"\d+"), False),
    (True, when("eq", True), True),
    (False, when("ne", True), True),
    (True, when("ne", True), False),
    (True, when("eq", "true"), True),
    (False, when("eq", "false"), True),
])
def test_holds(value, want, expected):
    assert hp.holds(value, want) is expected


@pytest.mark.parametrize("op", ["eq", "ne", "lt", "gt", "matches"])
def test_holds_none_value_is_false(op):
    assert hp.holds(None, when(op, "1")) is False


# snapshot

def test_snapshot_unreachable(monkeypatch):
    allow(monkeypatch)

    def call(tool, args):
        raise hp.Unreachable()

    assert hp.snapshot(call, tgt()) == {
        "ref": URL, "reachable": False, "holds": None, "value": None, "pred": "eq finished",
        "closed": False}


def test_snapshot_reachable_reads_through_get(monkeypatch):
    allow(monkeypatch)
    seen = []

    def call(tool, args):
        seen.append((tool, args))
        return {"status": 200, "body": '{"state":"finished"}'}

    assert hp.snapshot(call, tgt()) == {"ref": URL, "reachable": True, "holds": True,
                                        "value": "finished", "pred": "eq finished",
                                        "closed": False}
    assert seen == [("get", {"url": URL, "auth": None})]


def test_snapshot_bool_value_pred_reads_true(monkeypatch):
    allow(monkeypatch)
    result = hp.snapshot(lambda tool, args: {"status": 200, "body": '{"state": true}'},
                         tgt(when=when("eq", True)))
    assert result["holds"] is True
    assert result["pred"] == "eq true"


def test_snapshot_value_cut_to_64(monkeypatch):
    allow(monkeypatch)
    long = "x" * 100
    result = hp.snapshot(lambda tool, args: {"status": 200, "body": '{"state":"%s"}' % long},
                         tgt(when=when("matches", "x")))
    assert result["value"] == "x" * 64


def test_snapshot_validates_first(monkeypatch):
    allow(monkeypatch)

    def call(tool, args):
        raise AssertionError("must not be called")

    with pytest.raises(ValueError):
        hp.snapshot(call, tgt(when=when(op="contains")))


# advance and diff

def test_advance_unreachable_keeps_old_holds_and_drops_the_value():
    result = hp.advance(snap(True, True, "finished"), snap(False))
    assert (result["reachable"], result["holds"], result["value"]) == (False, True, None)


def test_advance_reachable_is_new_without_its_value():
    new = snap(True, False, "x")
    assert hp.advance(snap(True, True, "finished"), new) == dict(new, value=None)


def test_engine_writes_no_cursor_for_a_value_that_changes_every_poll(monkeypatch):
    allow(monkeypatch)
    replies = iter(['{"state":"ok-1"}', '{"state":"ok-2"}', '{"state":"ok-3"}', '{"state":"ok-4"}'])

    def call(tool, args):
        return {"status": 200, "body": next(replies)}

    watches = {"w1": {"source": "http_probe", "owner": "a@node-b", "cursor": None,
                      "target": tgt(when=when("matches", "^ok"))}}
    last = {}
    written = []
    for i in range(4):
        lines, cursors = engine.poll_watches(watches, lambda adapter: call, 1000 + 3600 * i, last)
        for line in cursors:
            _, wid, payload = line.split(" ", 2)
            watches[wid]["cursor"] = engine.decode(payload)["cursor"]
        written.append((lines, len(cursors)))
    # The first poll saves the raw snapshot, as for every adapter; the second saves it without
    # its value; after that a changing value writes nothing.
    assert written == [([], 1), ([], 1), ([], 0), ([], 0)]


def test_diff_reachable_to_unreachable():
    assert hp.diff(snap(True, False, "x"), snap(False)) == [URL + " unreachable"]


def test_diff_unreachable_to_reachable_true():
    assert hp.diff(snap(False, False, None), snap(True, True, "finished")) == [
        URL + " reachable again", URL + " now eq finished (value finished)"]


def test_diff_false_to_true_wakes_now():
    assert hp.diff(snap(True, False, "no"), snap(True, True, "finished")) == [
        URL + " now eq finished (value finished)"]


def test_diff_true_to_false_wakes_no_longer():
    assert hp.diff(snap(True, True, "finished"), snap(True, False, "no")) == [
        URL + " no longer eq finished"]


def test_diff_true_to_true_new_value_is_silent():
    assert hp.diff(snap(True, True, "finished"), snap(True, True, "finished2")) == []


def test_diff_none_to_true_is_silent():
    assert hp.diff(snap(True, None, None), snap(True, True, "finished")) == []


# engine

def test_engine_wakes_only_on_edges(monkeypatch):
    allow(monkeypatch)
    answers = ['{"state":"ok"}', '{"state":"ok-2"}', '{"state":"down"}', None,
               '{"state":"ok"}']
    replies = iter(answers)

    def call(tool, args):
        body = next(replies)
        if body is None:
            raise hp.Unreachable()
        return {"status": 200, "body": body}

    watches = {"w1": {"source": "http_probe", "owner": "a@node-b", "cursor": None,
                      "target": tgt(when=when("matches", "^ok"))}}
    last = {}
    polled = []
    for i in range(len(answers)):
        lines, cursors = engine.poll_watches(watches, lambda adapter: call,
                                             1000 + 3600 * i, last)
        for line in cursors:
            _, wid, payload = line.split(" ", 2)
            watches[wid]["cursor"] = engine.decode(payload)["cursor"]
        polled.append(lines)
    assert polled == [
        [],
        [],
        ["NEW w1 src=http_probe :: %s no longer matches ^ok" % URL],
        ["NEW w1 src=http_probe :: %s unreachable" % URL],
        ["NEW w1 src=http_probe :: %s reachable again" % URL,
         "NEW w1 src=http_probe :: %s now matches ^ok (value ok)" % URL],
    ]


# default_call and the opener

def test_default_opener_refuses_redirects_and_uses_no_proxy(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://proxy.example.test:3128")
    monkeypatch.setenv("http_proxy", "http://proxy.example.test:3128")
    handlers = hp._default_opener().handlers
    assert any(type(h) is hp._NoRedirect for h in handlers)
    assert not any(isinstance(h, urllib.request.ProxyHandler) for h in handlers)


def test_no_redirect_handler_follows_nothing():
    assert hp._NoRedirect().redirect_request(None, None, 302, "Found", {}, OTHER_URL) is None


def test_default_call_200_returns_status_and_body(monkeypatch):
    allow(monkeypatch)
    opener = FakeOpener(Resp(200, b'{"state":"finished"}'))
    result = hp.default_call("get", {"url": URL, "auth": None}, opener=opener)
    assert result == {"status": 200, "body": '{"state":"finished"}'}
    assert opener.requests[0][1] == hp.TIMEOUT


def test_default_call_body_capped_and_decoded_leniently(monkeypatch):
    allow(monkeypatch)
    opener = FakeOpener(Resp(200, b"ok\xff" + b"x" * hp.MAX_BODY))
    body = hp.default_call("get", {"url": URL, "auth": None}, opener=opener)["body"]
    assert body.startswith("ok�")
    assert len(body) == hp.MAX_BODY


@pytest.mark.parametrize("opener", [
    FakeOpener(Resp(500)),
    FakeOpener(raises=urllib.error.HTTPError(URL, 500, "boom", None, None)),
    FakeOpener(raises=urllib.error.HTTPError(URL, 302, "Found", None, None)),
    FakeOpener(raises=urllib.error.URLError("refused")),
    FakeOpener(raises=TimeoutError()),
])
def test_default_call_failures_are_unreachable(monkeypatch, opener):
    allow(monkeypatch)
    with pytest.raises(hp.Unreachable):
        hp.default_call("get", {"url": URL, "auth": None}, opener=opener)


def test_default_call_redirect_is_not_followed(monkeypatch):
    allow(monkeypatch)
    opener = FakeOpener(raises=urllib.error.HTTPError(URL, 302, "Found", None, None))
    with pytest.raises(hp.Unreachable):
        hp.default_call("get", {"url": URL, "auth": None}, opener=opener)
    assert len(opener.requests) == 1


def test_default_call_host_outside_allowlist_is_refused(monkeypatch):
    allow(monkeypatch)
    opener = FakeOpener(Resp(200, b"x"))
    with pytest.raises(ValueError) as exc:
        hp.default_call("get", {"url": OTHER_URL, "auth": None}, opener=opener)
    assert str(exc.value) == "probe host not allowed: other.example.test"
    assert opener.requests == []


def test_default_call_only_get(monkeypatch):
    allow(monkeypatch)
    with pytest.raises(ValueError):
        hp.default_call("post", {"url": URL, "auth": None}, opener=FakeOpener(Resp(200)))


def test_default_call_basic_auth_header(monkeypatch):
    allow(monkeypatch, auth=AUTH)
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", HOST)
    opener = FakeOpener(Resp(200, b"ok"))
    hp.default_call("get", {"url": URL, "auth": "basic"}, opener=opener)
    expected = "Basic " + base64.b64encode(AUTH.encode("utf-8")).decode("ascii")
    assert opener.requests[0][0].get_header("Authorization") == expected


def test_default_call_no_auth_sends_no_authorization(monkeypatch):
    allow(monkeypatch, auth=AUTH)
    opener = FakeOpener(Resp(200, b"ok"))
    hp.default_call("get", {"url": URL, "auth": None}, opener=opener)
    assert opener.requests[0][0].get_header("Authorization") is None


def test_default_call_basic_auth_unavailable(monkeypatch):
    allow(monkeypatch)
    opener = FakeOpener(Resp(200, b"ok"))
    with pytest.raises(ValueError) as exc:
        hp.default_call("get", {"url": URL, "auth": "basic"}, opener=opener)
    assert str(exc.value) == "probe basic auth unavailable"
    assert opener.requests == []


def test_unreachable_text_never_holds_basic_auth(monkeypatch):
    allow(monkeypatch, auth=AUTH)
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", HOST)
    opener = FakeOpener(raises=urllib.error.URLError("refused"))
    with pytest.raises(hp.Unreachable) as exc:
        hp.default_call("get", {"url": URL, "auth": "basic"}, opener=opener)
    assert "secret-pass" not in str(exc.value)


COMPLEX_PROBE = [
    (tgt(json_path=None, pattern="(a+)+$"), "probe pattern is too complex"),
    (tgt(when=when(op="matches", value="(x*)*y")), "probe when value is too complex"),
]


@pytest.mark.parametrize("bad, text", COMPLEX_PROBE, ids=["pattern", "when-value"])
def test_validate_refuses_a_complex_regex(monkeypatch, bad, text):
    allow(monkeypatch)
    with pytest.raises(ValueError) as exc:
        hp.validate(bad)
    assert str(exc.value) == text


def test_extract_reads_only_the_first_64_KiB_of_the_body():
    body = "a" * 69999 + "x"
    assert hp.extract(body, tgt(json_path=None, pattern="x$")) is None
    assert hp.extract(body, tgt(json_path=None, pattern="a")) == "a"


def test_holds_matches_reads_only_the_first_64_KiB_of_the_value():
    value = "a" * 69999 + "x"
    assert hp.holds(value, when(op="matches", value="x$")) is False
    assert hp.holds(value, when(op="matches", value="a")) is True


@pytest.mark.parametrize("error", [
    http.client.IncompleteRead(b""),
    http.client.BadStatusLine("x"),
    http.client.LineTooLong("header"),
], ids=["incomplete-read", "bad-status-line", "line-too-long"])
def test_default_call_http_exception_is_unreachable(monkeypatch, error):
    allow(monkeypatch)
    with pytest.raises(hp.Unreachable):
        hp.default_call("get", {"url": URL, "auth": None}, opener=FakeOpener(raises=error))


SLOW = [
    pytest.param("(a|a)*$", "a" * 40 + "!", id="exponential"),
    pytest.param(r"\d*\d*\d*\d*x", "1" * 2000, id="polynomial"),
]


@pytest.mark.parametrize("pattern, body", SLOW)
def test_extract_gives_none_for_a_slow_pattern_within_the_bound(pattern, body, short_regex_bound):
    started = time.monotonic()
    assert hp.extract(body, {"pattern": pattern}) is None
    assert time.monotonic() - started < short_regex_bound + 1.5


@pytest.mark.parametrize("pattern, body", SLOW)
def test_holds_is_false_for_a_slow_pattern_within_the_bound(pattern, body, short_regex_bound):
    started = time.monotonic()
    assert hp.holds(body, {"op": "matches", "value": pattern}) is False
    assert time.monotonic() - started < short_regex_bound + 1.5


# basic auth only over https to the one auth host

HTTP_URL = "http://probe.example.test/status"
NEEDS_HTTPS = "probe basic auth needs https"
NOT_THIS_HOST = "probe basic auth is not for this host"


def test_basic_auth_refused_over_http(monkeypatch):
    allow(monkeypatch, auth=AUTH)
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", HOST)
    with pytest.raises(ValueError) as exc:
        hp.validate(tgt(url=HTTP_URL, auth="basic"))
    assert str(exc.value) == NEEDS_HTTPS


def test_basic_auth_accepted_over_https_to_the_auth_host(monkeypatch):
    allow(monkeypatch, auth=AUTH)
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", "PROBE.example.test")
    hp.validate(tgt(auth="basic"))


def test_basic_auth_refused_to_another_allowlisted_host(monkeypatch):
    allow(monkeypatch, hosts=HOST + ",other.example.test", auth=AUTH)
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", HOST)
    with pytest.raises(ValueError) as exc:
        hp.validate(tgt(url=OTHER_URL, auth="basic"))
    assert str(exc.value) == NOT_THIS_HOST


@pytest.mark.parametrize("port", [8443, 80, 1])
def test_basic_auth_refused_to_another_port_on_the_auth_host(monkeypatch, port):
    allow(monkeypatch, auth=AUTH)
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", HOST)
    with pytest.raises(ValueError) as exc:
        hp.validate(tgt(url="https://%s:%d/x" % (HOST, port), auth="basic"))
    assert str(exc.value) == NOT_THIS_HOST


def test_basic_auth_accepted_on_explicit_port_443(monkeypatch):
    allow(monkeypatch, auth=AUTH)
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", HOST)
    hp.validate(tgt(url="https://%s:443/x" % HOST, auth="basic"))


def test_basic_auth_refused_when_auth_host_unset(monkeypatch):
    allow(monkeypatch, auth=AUTH)
    with pytest.raises(ValueError) as exc:
        hp.validate(tgt(auth="basic"))
    assert str(exc.value) == NOT_THIS_HOST


def test_request_path_refuses_basic_auth_over_http_without_sending(monkeypatch):
    allow(monkeypatch, auth=AUTH)
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", HOST)
    opener = FakeOpener(Resp(200, b"ok"))
    with pytest.raises(ValueError) as exc:
        hp.default_call("get", {"url": HTTP_URL, "auth": "basic"}, opener=opener)
    assert str(exc.value) == NEEDS_HTTPS
    assert opener.requests == []


def test_request_path_refuses_basic_auth_to_another_host_without_sending(monkeypatch):
    allow(monkeypatch, hosts=HOST + ",other.example.test", auth=AUTH)
    monkeypatch.setenv("WATCHWIRE_PROBE_AUTH_HOST", HOST)
    opener = FakeOpener(Resp(200, b"ok"))
    with pytest.raises(ValueError) as exc:
        hp.default_call("get", {"url": OTHER_URL, "auth": "basic"}, opener=opener)
    assert str(exc.value) == NOT_THIS_HOST
    assert opener.requests == []


def test_the_default_opener_trusts_the_same_ca_as_the_mcp_client():
    from watchwire_mcp import mcpcall
    held = [h for h in hp._default_opener().handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert [h._context for h in held] == [mcpcall.CTX]


@pytest.mark.parametrize("interval", [60, 86400])
def test_validate_takes_an_interval_in_bounds(monkeypatch, interval):
    allow(monkeypatch)
    hp.validate(tgt(interval=interval))
    assert hp.poll_gap(tgt(interval=interval)) == interval


@pytest.mark.parametrize("interval", [59, 86401, True, 60.0, "3600"])
def test_validate_refuses_a_bad_interval(monkeypatch, interval):
    allow(monkeypatch)
    with pytest.raises(ValueError, match="^probe interval must be an integer 60 to 86400 seconds$"):
        hp.validate(tgt(interval=interval))


def test_poll_gap_without_an_interval_is_the_shortest():
    assert hp.poll_gap(tgt()) == 60
