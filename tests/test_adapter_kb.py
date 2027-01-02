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


def lines_for_target(target, *items, clock=None):
    """Same as lines_for, but with a custom target and (optionally) a controllable clock."""
    call = answers(*items)
    watch = {"source": "kb", "target": target}
    out, last = [], {}
    clock = clock or (lambda: 1000.0)
    for n in range(len(items)):
        lines, cursors = _poll(watch, call, 1000 + n * 60, last, clock)
        out.append([line.split(" :: ")[1] for line in lines])
        if cursors:
            watch.update(engine.decode(cursors[0].split()[-1]))
    return out


def _poll(watch, call, now, last, clock):
    """engine.poll_watches, but with the kb adapter's own snapshot clock patched for the run."""
    import watchwire_mcp.adapters.kb as kb_module
    orig = kb_module.snapshot

    def patched(c, target, clock=clock):
        return orig(c, target, clock=clock)
    kb_module.snapshot = patched
    try:
        return engine.poll_watches({"w": watch}, lambda adapter: call, now, last)
    finally:
        kb_module.snapshot = orig


@pytest.mark.parametrize("condition", [{"pattern": "["}, {"pattern": ""}, {"pattern": "x", "group": 1},
                                        {"pattern": "(a+)+$"}, 5])
def test_a_bad_condition_is_refused(condition):
    with pytest.raises(ValueError):
        kb.check_target({"topic": "a-topic", "condition": condition})


def test_a_good_condition_is_accepted():
    kb.check_target({"topic": "a-topic", "condition": {"pattern": r"status: (\w+)"}})


@pytest.mark.parametrize("quiet_after", [3599, -1, "1h", True])
def test_a_bad_quiet_after_is_refused(quiet_after):
    with pytest.raises(ValueError, match="quiet_after"):
        kb.check_target({"topic": "a-topic", "quiet_after": quiet_after})


def test_quiet_after_floor_is_accepted():
    kb.check_target({"topic": "a-topic", "quiet_after": 3600})


def test_condition_wakes_edge_triggered_only():
    # With a condition set, an edit alone is silent: no "changed" line, ever — only the edge, the quiet
    # line, or a removal wake anyone (routing whisper f8760bbd366c, gap 2 of 94935aab3a7a's KB closure watch).
    target = {"topic": "a-topic", "condition": {"pattern": r"- \[ \]"}}
    assert lines_for_target(target,
                             ok("# T\n- [ ] open"), ok("# T\n- [ ] open"), ok("# T\n- [x] done")) == [
        [], [], ["KB topic a-topic no longer matches its condition"]]


def test_condition_suppresses_the_changed_line_but_plain_kb_keeps_it():
    # A condition watch wakes only on its edge for an edit that does not flip the predicate.
    target = {"topic": "a-topic", "condition": {"pattern": r"never-matches"}}
    assert lines_for_target(target, ok("one"), ok("two"), ok("three")) == [[], [], []]
    # A plain kb watch with no condition keeps the "changed" line (unaffected by the fix above).
    assert lines_for(ok("one"), ok("two")) == [[], ["KB topic a-topic changed: two"]]


def test_condition_negate_wakes_when_a_present_pattern_disappears():
    target = {"topic": "a-topic", "condition": {"pattern": r"- \[ \]", "negate": True}}
    assert lines_for_target(target,
                             ok("# T\n- [ ] open"), ok("# T\n- [x] done")) == [
        [], ["KB topic a-topic now matches its condition"]]


def test_condition_since_gates_on_the_matched_text():
    target = {"topic": "a-topic", "condition": {"pattern": r"as of (\S+)", "since": "2027-01-01"}}
    assert lines_for_target(target,
                             ok("as of 2026-12-31"), ok("as of 2027-01-02")) == [
        [], ["KB topic a-topic now matches its condition"]]


def test_quiet_after_fires_once_per_quiet_spell():
    clock = iter([1000.0, 5000.0, 5100.0, 5200.0]).__next__
    target = {"topic": "a-topic", "condition": {"pattern": r"never-matches"}, "quiet_after": 3600}
    assert lines_for_target(target, ok("body"), ok("body"), ok("body"), ok("body new"), clock=clock) == [
        [], ["KB topic a-topic quiet for 4000 seconds with its condition still false"], [], []]


def test_quiet_never_fires_on_the_same_poll_the_body_changed():
    # routing whisper 92db4132f0ba, gap 3: old.changed_at is stale once the body moves, so a naive elapsed
    # check can cross quiet_after on the very poll that reset it. body "x" at t=0, "y" at t=4000 — the
    # change itself must stay silent (no condition, so no edge line either) and no quiet line fires.
    clock = iter([0.0, 4000.0]).__next__
    target = {"topic": "a-topic", "condition": {"pattern": r"^done"}, "quiet_after": 3600}
    assert lines_for_target(target, ok("x"), ok("y"), clock=clock) == [[], []]


def test_a_catastrophic_pattern_is_refused_at_add_time():
    with pytest.raises(ValueError, match="too complex"):
        kb.check_target({"topic": "a-topic", "condition": {"pattern": r"^(a+)+$"}})


def test_a_pattern_that_would_hang_reads_as_unresolved_never_a_known_match(monkeypatch):
    # regex_too_complex lets this one through (no nested repeat, no backreference) but it is still slow on
    # a crafted input; the subprocess timeout must recover rather than hang, and the unresolved read must
    # never be taken as a known False (routing whisper 8ce41c4d9198, gap 1: negate must never turn an
    # unresolved answer into a match).
    from watchwire_mcp import checks
    monkeypatch.setattr(checks, "REGEX_TIMEOUT", 0.5)
    condition = {"pattern": r"(a|a)*b"}
    assert kb._matches(condition, "a" * 5000) is None
    negated = {"pattern": r"(a|a)*b", "negate": True}
    assert kb._matches(negated, "a" * 5000) is None


def test_condition_matches_an_anchored_pattern_past_the_first_line():
    condition = {"pattern": r"^- \[ \]"}
    assert kb._matches(condition, "# Title\nsome text\n- [ ] open item on line 3") is True


def test_condition_reads_the_whole_body_past_the_old_65536_char_cut():
    # routing whisper 8ce41c4d9198, gap 1: bounded_search's REGEX_TEXT_MAX cut missed a mark deep in a
    # long tracker; _matches must search the whole body, not the first 65,536 characters of it.
    from watchwire_mcp.checks import REGEX_TEXT_MAX
    body = ("x" * (REGEX_TEXT_MAX + 5000)) + "- [ ] close: open item past the old cut"
    condition = {"pattern": r"- \[ \] close:"}
    assert kb._matches(condition, body) is True
    negated = {"pattern": r"- \[ \] close:", "negate": True}
    assert kb._matches(negated, body) is False


def test_an_edge_survives_an_unresolved_poll_in_between():
    # routing whisper 62b66f436c2c: a single failed search must not erase the last known truth the next
    # edge compares against. open, one failed search, then closed: the close must still wake once.
    condition = {"pattern": r"- \[ \]", "negate": True}
    target = {"topic": "a-topic", "condition": condition}
    from watchwire_mcp.checks import resolved_search as _real
    calls = iter([ok("- [ ] open"), ok("- [ ] open"), ok("- [x] done")])
    import watchwire_mcp.adapters.kb as kb_module

    def flaky_search(pattern, text, timeout=None, flags=0):
        if "open" in text:
            return False, False, None  # unresolved, as if the search timed out
        return _real(pattern, text, flags=flags)
    kb_module.resolved_search = flaky_search
    try:
        assert lines_for_target(target, *calls) == [[], [], ["KB topic a-topic now matches its condition"]]
    finally:
        kb_module.resolved_search = _real


def test_five_unresolved_polls_in_a_row_wake_once():
    condition = {"pattern": r"never-matches"}
    target = {"topic": "a-topic", "condition": condition}
    import watchwire_mcp.adapters.kb as kb_module
    from watchwire_mcp.checks import resolved_search as _real

    def always_fails(pattern, text, timeout=None, flags=0):
        return False, False, None
    kb_module.resolved_search = always_fails
    try:
        out = lines_for_target(target, *[ok("body")] * 7)
    finally:
        kb_module.resolved_search = _real
    flat = [line for polled in out for line in polled]
    assert flat == ["KB topic a-topic condition could not be read for 5 polls in a row"]


def test_a_first_write_wakes_even_with_a_condition_that_does_not_yet_match():
    # reviewer finding A on 34ca216: a topic's first write was silently dropped when a condition is set
    # and the body does not yet satisfy it — existence, unlike an edit, always wakes.
    target = {"topic": "a-topic", "condition": {"pattern": "never-matches"}}
    assert lines_for_target(target, MISSING, ok("# New\nbody")) == [
        [], ["KB topic a-topic written: New"]]


def test_removal_never_also_carries_a_condition_line():
    # reviewer finding B on 34ca216: removing a topic whose condition was last known true must fire only
    # "removed", never a second "no longer matches its condition" line for the same event.
    target = {"topic": "a-topic", "condition": {"pattern": "body"}}
    assert lines_for_target(target, ok("body"), MISSING) == [
        [], ["KB topic a-topic removed"]]


def test_quiet_after_needs_no_condition_to_fire():
    target = {"topic": "a-topic", "quiet_after": 3600}
    clock = iter([1000.0, 5000.0]).__next__
    assert lines_for_target(target, ok("body"), ok("body"), clock=clock) == [
        [], ["KB topic a-topic quiet for 4000 seconds with its condition still false"]]
