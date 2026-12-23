"""A tool that returns a list reads as that list, whatever its length. FastMCP sends one text block per
item, so the joined text alone parses for one item only."""

import json

import pytest

from watchwire_mcp import mcpcall
from watchwire_mcp.adapters import mcp as adapter


def client(result):
    c = mcpcall.Client.__new__(mcpcall.Client)
    c.n = 0
    c._post = lambda body, expect=True: {"result": result}
    return c


def blocks(items):
    return [{"type": "text", "text": json.dumps(i)} for i in items]


ROWS = [{"name": "H2D", "on": True}, {"name": "A1", "on": False}, {"name": "X1", "on": True}]


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_a_list_answer_is_the_whole_list(count):
    rows = ROWS[:count]
    out = client({"content": blocks(rows), "structuredContent": {"result": rows}}).call("t", {})
    assert out == rows


def test_a_select_path_reaches_every_item_of_a_list_answer():
    out = client({"content": blocks(ROWS), "structuredContent": {"result": ROWS}}).call("t", {})
    assert adapter.pick(out, adapter.parse_select("[*].name")) == ["H2D", "A1", "X1"]


@pytest.mark.parametrize("result, want", [
    ({"content": blocks([{"a": 1}]), "structuredContent": {"a": 1}}, {"a": 1}),
    ({"content": blocks([{"a": 1}])}, {"a": 1}),
    ({"content": blocks([{"result": [1], "more": 2}]), "structuredContent": {"result": [1], "more": 2}},
     {"result": [1], "more": 2}),
    ({"content": blocks([{"result": [1, 2]}]), "structuredContent": {"result": [1, 2]}}, {"result": [1, 2]}),
    ({"content": [{"type": "text", "text": '{"b": 2}'}], "structuredContent": {"result": '{"b": 2}'}}, {"b": 2}),
    ({"content": [{"type": "text", "text": "plain"}], "structuredContent": {"result": "plain"}}, "plain"),
], ids=["object", "no-structured", "own-result-key", "only-a-result-key", "json-string", "plain-text"])
def test_every_other_answer_reads_as_before(result, want):
    assert client(result).call("t", {}) == want
