"""mail adapter tests: a fake mailbox behind a fake call, and the engine end to end. No network."""
import pytest

from watchwire_mcp import config, engine
from watchwire_mcp.adapters import mail as a

TARGET = {"query": "subject:nightly report", "subject": "Nightly Report"}


def msg(mid, at, subject="RE: Nightly report", name="Pat Doe", body="secret body text"):
    return {"Id": mid, "ReceivedDateTime": "2026-12-16T%sZ" % at, "Subject": subject, "BodyPreview": body,
            "From": {"EmailAddress": {"Name": name, "Address": "pat@example.test"}}}


class Mailbox:
    def __init__(self, *found, drafts=()):
        self.found, self.drafts, self.calls = list(found), list(drafts), []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return {"messages": list(self.drafts if tool == "mail_list" else self.found)}


class Watch:
    """One watch polled through the engine, with its cursor carried as the store carries it."""

    def __init__(self, box, target=TARGET):
        self.box, self.now = box, 0
        self.w = {"source": "mail", "target": target, "owner": "me@h", "expires": None, "cursor": None,
                  "closed": False, "stopped": None}

    def poll(self, save=True):
        self.now += 60
        lines, cursors = engine.poll_watches({"w1": self.w}, lambda adapter: self.box, self.now, {})
        if save:
            for line in cursors:
                self.w["cursor"] = engine.decode(line.split(" ", 2)[2])["cursor"]
        return lines


def test_contract():
    assert (a.SOURCE, a.MOUNT, a.MIN_POLL) == ("mail", "az-teams-mcp", 300)


def test_reads_the_search_then_the_drafts():
    box = Mailbox(msg("1", "10:00:00"))
    a.snapshot(box, TARGET)
    assert box.calls == [("mail_search", {"query": "subject:nightly report", "count": 100}),
                         ("mail_list", {"folder": "Drafts", "count": 100})]


def test_first_poll_is_silent_then_a_new_message_wakes_once():
    box = Mailbox(msg("1", "10:00:00"))
    watch = Watch(box)
    assert watch.poll() == []
    box.found.insert(0, msg("2", "11:00:00", name="Sam Roe"))
    assert watch.poll() == ["NEW w1 src=mail :: Mail from Sam Roe at 2026-12-16T11:00:00Z: RE: Nightly report"]
    assert watch.poll() == []


def test_an_empty_search_then_a_first_message_wakes():
    box = Mailbox()
    watch = Watch(box)
    assert watch.poll() == []
    box.found.append(msg("1", "10:00:00"))
    assert len(watch.poll()) == 1


def test_the_body_never_reaches_a_line_or_the_cursor():
    box = Mailbox()
    watch = Watch(box)
    watch.poll()
    box.found.append(msg("1", "10:00:00"))
    assert "secret" not in str(watch.poll()) and "secret" not in str(watch.w["cursor"])


def test_a_failed_wake_is_told_again():
    box = Mailbox(msg("1", "10:00:00"))
    watch = Watch(box)
    watch.poll()
    box.found.insert(0, msg("2", "11:00:00"))
    assert watch.poll(save=False) == watch.poll() != []


def test_moved_mail_with_a_new_id_wakes_nobody():
    box = Mailbox(msg("1", "10:00:00"))
    watch = Watch(box)
    watch.poll()
    box.found = [msg("1-moved", "10:00:00")]
    assert watch.poll() == []


def test_deleted_then_restored_mail_wakes_nobody():
    newest, older = msg("2", "11:00:00"), msg("1", "10:00:00")
    box = Mailbox(newest, older)
    watch = Watch(box)
    watch.poll()
    box.found = [older]
    assert watch.poll() == []
    box.found = [newest, older]
    assert watch.poll() == []


def test_an_old_message_that_enters_the_search_wakes_nobody():
    box = Mailbox(msg("2", "11:00:00"))
    watch = Watch(box)
    watch.poll()
    box.found.append(msg("1", "10:00:00"))
    assert watch.poll() == []


def test_deleting_the_newest_mail_does_not_reopen_the_past():
    box = Mailbox(msg("3", "11:00:00"), msg("1", "10:00:00"))
    watch = Watch(box)
    watch.poll()
    box.found = [msg("1", "10:00:00")]
    watch.poll()
    box.found = [msg("2", "10:30:00", name="Old Ola"), msg("1", "10:00:00")]
    assert watch.poll() == []


def test_a_message_indexed_late_still_wakes():
    box = Mailbox(msg("1", "10:00:00"))
    watch = Watch(box)
    watch.poll()
    box.found.insert(0, msg("3", "11:00:00"))
    watch.poll()
    box.found.insert(1, msg("2", "10:50:00", name="Late Lee"))
    assert watch.poll() == ["NEW w1 src=mail :: Mail from Late Lee at 2026-12-16T10:50:00Z: RE: Nightly report"]


def test_another_subject_is_left_out_and_the_match_ignores_case():
    box = Mailbox()
    watch = Watch(box)
    watch.poll()
    box.found = [msg("2", "11:00:00", subject="Lunch"), msg("1", "10:00:00", subject="Automatic reply: NIGHTLY REPORT")]
    assert [l.rsplit(": ", 2)[1:] for l in watch.poll()] == [["Automatic reply", "NIGHTLY REPORT"]]


def test_without_subject_every_hit_counts():
    box = Mailbox()
    watch = Watch(box, {"query": "lunch"})
    watch.poll()
    box.found = [msg("1", "10:00:00", subject="Noon")]
    assert len(watch.poll()) == 1


def test_a_draft_does_not_wake_and_the_sent_mail_does():
    box = Mailbox()
    watch = Watch(box)
    watch.poll()
    draft = msg("d", "10:00:00", name="Me")
    box.found, box.drafts = [draft], [draft]
    assert watch.poll() == []
    box.found, box.drafts = [msg("s", "10:05:00", name="Me")], []
    assert len(watch.poll()) == 1


def test_a_message_with_no_sender_or_subject_still_wakes():
    box = Mailbox()
    watch = Watch(box, {"query": "x"})
    watch.poll()
    box.found = [{"Id": "1", "ReceivedDateTime": "2026-12-16T10:00:00Z", "Subject": None, "From": None}]
    assert watch.poll() == ["NEW w1 src=mail :: Mail from unknown sender at 2026-12-16T10:00:00Z: (no subject)"]


def many(start, count, subject="RE: Nightly report"):
    return [msg("%s-%d" % (start, i), "%02d:%02d:%02d" % (start, i // 60, i % 60), subject=subject)
            for i in reversed(range(count))]


def test_a_read_too_short_to_reach_back_says_so_once():
    box = Mailbox(msg("1", "10:00:00"))
    watch = Watch(box)
    watch.poll()
    box.found = many(12, 100)
    lines = watch.poll()
    assert lines[0] == "NEW w1 src=mail :: Mail search full: over 100 messages since the last read, older ones may be missed"
    assert len(lines) == 101
    assert watch.poll() == []


def test_a_busy_search_whose_wanted_subject_is_old_does_not_repeat_the_full_line():
    box = Mailbox(*many(12, 99, subject="Lunch"), msg("1", "10:00:00"))
    watch = Watch(box)
    watch.poll()
    box.found = many(12, 100, subject="Lunch")
    assert watch.poll() == []
    assert watch.poll() == []


def test_the_cursor_keeps_only_rows_that_could_still_be_new():
    box = Mailbox(msg("2", "11:00:00"), msg("1", "10:00:00"))
    watch = Watch(box)
    watch.poll()
    watch.poll()
    assert [r[0] for r in watch.w["cursor"]["mail"]] == ["2026-12-16T11:00:00Z"]


def test_an_answer_with_no_message_list_is_an_error_not_an_empty_mailbox():
    with pytest.raises(RuntimeError, match="mail_search gave no message list"):
        a.snapshot(lambda tool, args: {"error": "signed out"}, TARGET)


@pytest.mark.parametrize("target, text", [
    ({"query": ""}, "mail query must be 1 to 200 printable characters on one line"),
    ({"query": "  "}, "mail query must be"),
    ({"query": 5}, "mail query must be"),
    ({"query": "x" * 201}, "mail query must be"),
    ({"query": "a\nb"}, "mail query must be"),
    ({"query": "a", "subject": ""}, "mail subject must be"),
    ({"query": 'subject:"a b"'}, "mail query may not hold a double quote"),
    ({"query": "a", "mailbox": ""}, "mail mailbox must be one mail address"),
    ({"query": "a", "mailbox": "pat"}, "mail mailbox must be"),
    ({"query": "a", "mailbox": "pat@example.test, sam@example.test"}, "mail mailbox must be"),
    ({"query": "a", "mailbox": ["pat@example.test"]}, "mail mailbox must be"),
])
def test_bad_targets_are_refused(target, text):
    with pytest.raises(ValueError, match=text):
        a.check_target(target)


def test_good_targets_pass():
    a.check_target(TARGET)
    a.check_target({"query": "x" * 200, "subject": 'say "hi"', "mailbox": "pat.doe+bills@example.test"})


def test_a_named_mailbox_goes_to_both_reads():
    calls = []

    def call(tool, args):
        calls.append(args.get("mailbox"))
        return {"mailbox": "pat@example.test", "messages": [msg("1", "10:00:00")] if tool == "mail_search" else []}
    assert len(a.snapshot(call, {**TARGET, "mailbox": "Pat@example.test"})["mail"]) == 1
    assert calls == ["Pat@example.test"] * 2


@pytest.mark.parametrize("answer", [{}, {"mailbox": None}, {"mailbox": "sam@example.test"}])
def test_a_server_that_read_another_mailbox_is_refused(answer):
    with pytest.raises(ValueError, match="cannot choose a mailbox"):
        a.snapshot(lambda tool, args: {"messages": [], **answer}, {**TARGET, "mailbox": "pat@example.test"})


@pytest.mark.parametrize("value, mount", [(None, "az-teams-mcp"), (" ", "az-teams-mcp"), ("post-mcp", "post-mcp")])
def test_the_setting_names_the_mail_server(monkeypatch, value, mount):
    monkeypatch.delenv("WATCHWIRE_MAIL_MCP", raising=False)
    if value is not None:
        monkeypatch.setenv("WATCHWIRE_MAIL_MCP", value)
    assert config.mail_mount() == mount
