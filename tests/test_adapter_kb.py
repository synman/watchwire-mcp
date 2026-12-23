"""The kb source: one knowledge topic, woken on each text change."""

import pytest

from watchwire_mcp import digest, engine
from watchwire_mcp.adapters import kb


def answers(*items):
    queue = list(items)

    def call(tool, args):
        assert (tool, args) == ("kb_get", {"topic": "a-topic", "response_format": "json"})
        return queue.pop(0)
    return call


def ok(body, **extra):
    return dict({"status": "ok", "topic": "a-topic", "body": body, "fetched_at": "2026-12-21"}, **extra)


MISSING = {"status": "not-found", "topic": "a-topic"}


def lines_for(*items):
    """The NEW lines of one watch polled once per answer, with the cursor kept as the poller keeps it."""
    call = answers(*items)
    watch = {"source": "kb", "target": {"topic": "a-topic"}}
    out, last = [], {}
    for n in range(len(items)):
        lines, cursors = engine.poll_watches({"w": watch}, lambda adapter: call, 1000 + n * 60, last)
        out.append([line.split(" :: ")[1] for line in lines])
        if cursors:
            watch.update(engine.decode(cursors[0].split()[-1]))
    return out


def test_every_edit_wakes_once_and_needs_no_rearming():
    assert lines_for(ok("# One\nx"), ok("# One\ny"), ok("# One\ny"), ok("# Two\nz")) == [
        [], ["KB topic a-topic changed: One"], [], ["KB topic a-topic changed: Two"]]


def test_a_topic_not_written_yet_wakes_when_it_is_and_when_it_goes():
    assert lines_for(MISSING, MISSING, ok("# Answer"), MISSING) == [
        [], [], ["KB topic a-topic written: Answer"], ["KB topic a-topic removed"]]


def test_a_metadata_change_alone_wakes_nobody():
    assert lines_for(ok("# One"), ok("# One", fetched_at="2026-12-22", keywords=["n"])) == [[], []]


@pytest.mark.parametrize("answer", ["text", {"status": "error"}, {"status": "ok"}, None])
def test_an_unreadable_answer_is_an_error_never_a_removal(answer):
    with pytest.raises(RuntimeError, match="kb: topic did not read: a-topic"):
        kb.snapshot(answers(answer), {"topic": "a-topic"})


@pytest.mark.parametrize("topic", ["", "a b", "../x", "skill://x", 5, None, "a" * 201])
def test_a_bad_topic_is_refused(topic):
    with pytest.raises(ValueError, match="kb topic must be a topic key"):
        kb.check_target({"topic": topic})


LONG = "isaac-observability-some-long-topic-key-with-a-date-2026-12-21"
TOKEN = "Ab3" * 15


@pytest.mark.parametrize("end", ["written: A heading", "changed: A heading", "removed"])
def test_the_wake_keeps_a_long_topic_key_readable(end):
    line = "NEW w src=kb :: KB topic %s %s" % (LONG, end)
    assert digest.mask(line) == line


def test_a_token_in_the_heading_is_still_masked():
    line = "NEW w src=kb :: KB topic %s changed: key %s" % (LONG, TOKEN)
    assert digest.mask(line) == "NEW w src=kb :: KB topic %s changed: key [masked 45 chars]" % LONG


def test_another_source_cannot_use_the_topic_form_to_show_a_token():
    line = "NEW w src=chat :: KB topic %s changed: x" % TOKEN
    assert TOKEN not in digest.mask(line)
