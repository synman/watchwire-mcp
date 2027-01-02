"""Watch helper tests: the transient-fault rule and the mount call's client drop, and the chat poll over saved reads (poll_once, options). Fakes only: no network, no vault."""
import json, os, tempfile, time, unittest, urllib.error
import socket, ssl
import shutil
import pytest
from types import SimpleNamespace
from unittest import mock
from watchwire_mcp import checks, watch


FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "channel_read.json")


class FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def call(self, tool, args):
        self.calls.append((tool, args))
        return self.payload


def msg(i, text):
    return {"id": str(i), "ts": "t", "type": "RichText/Html", "sender": "s", "text": text}


class MultiClient:
    """Serves each chat's messages at or above sinceEpochMs, keyed by chat id."""

    def __init__(self, store):
        self.store = store

    def call(self, tool, args):
        since = int(args["sinceEpochMs"])
        return {"messages": [m for m in self.store[args["chatId"]] if int(m["id"]) >= since], "complete": True}


class WatchTransientTests(unittest.TestCase):
    def test_http_5xx_is_transient_and_http_4xx_is_not(self):
        self.assertTrue(watch.watch_transient(urllib.error.HTTPError("u", 503, "x", None, None)))
        self.assertFalse(watch.watch_transient(urllib.error.HTTPError("u", 404, "x", None, None)))

    def test_network_and_bad_json_faults_are_transient(self):
        for e in (urllib.error.URLError("dns"), socket.timeout("t"), TimeoutError("t"), ConnectionError("c"),
                  ssl.SSLError("tls"), json.JSONDecodeError("bad", "doc", 0)):
            self.assertTrue(watch.watch_transient(e), repr(e))

    def test_each_transient_text_marker_is_transient(self):
        for word in ("quota", "timed out", "timeout", "temporarily", "connection reset",
                     "connection refused", "nodename nor servname", "name or service not known",
                     "bad gateway", "service unavailable", "gateway time-out"):
            self.assertTrue(watch.watch_transient(RuntimeError("x %s y" % word)), word)

    def test_each_transient_http_status_is_transient(self):
        for text in ("HTTP 502 bad gateway", "status 503", "code 504"):
            self.assertTrue(watch.watch_transient(RuntimeError(text)), text)

    def test_ids_and_other_numbers_are_not_transient(self):
        self.assertFalse(watch.watch_transient(RuntimeError("PR 1429 gone")))
        self.assertFalse(watch.watch_transient(RuntimeError("HTTP 500 is not in the list")))

    def test_a_record_not_found_value_error_is_not_transient(self):
        self.assertFalse(watch.watch_transient(ValueError("servicenow: record not found: {'sys_id': 'ab429cd'}")))
        self.assertFalse(watch.watch_transient(ValueError("request timed out")))



class WatchCallTests(unittest.TestCase):
    def test_a_raising_mount_call_forgets_the_mount_and_a_later_call_builds_a_fresh_client(self):
        for exc in (RuntimeError("tool error: boom"), ConnectionError("reset")):
            made = []

            class Client1:
                def __init__(self, fail):
                    self.fail = fail

                def call(self, tool, args):
                    if self.fail:
                        raise exc
                    return {"ok": True}

            def fake_client_for(mount):
                made.append(mount)
                return Client1(fail=len(made) == 1)

            call = watch.watch_call(SimpleNamespace(MOUNT="m"))
            with mock.patch.object(watch, "client_for", side_effect=fake_client_for), \
                    mock.patch.object(watch, "forget") as forget:
                with self.assertRaises(type(exc)):
                    call("t", {})
                forget.assert_called_once_with("m")
                self.assertEqual(call("t", {}), {"ok": True})
            self.assertEqual(made, ["m", "m"])



class ChatWatchTests(unittest.TestCase):
    OP = "8:orgid:ABCDEF00-0000-4000-8000-000000000001"

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        # poll_once sleeps gap=2.0 s after each chat read; the cases that assert on the sleep patch it themselves.
        sleeper = mock.patch.object(watch.time, "sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.state = os.path.join(self.dir, "chatwatch.json")
        with open(FIXTURE) as f:
            # The saved read is marked incomplete; the cases below set completeness themselves.
            self.read = dict(json.load(f), complete=True)


    def chats(self, last_seen_ms, **keys):
        state = {"chats": {"helper-bot": dict({"id": self.read["chat_id"], "last_seen_ms": last_seen_ms}, **keys)}}
        return watch.options(state)

    def test_poll_once_from_zero_returns_one_line_per_message(self):
        lines = watch.poll_once(FakeClient(self.read), self.chats(0))
        msgs = self.read["messages"]
        self.assertEqual(len(lines), len(msgs))
        for line, m in zip(lines, msgs):
            self.assertIn("type=%s " % m["type"], line)
            self.assertIn("id=%s " % m["id"], line)

    def test_poll_once_from_middle_id_returns_only_newer(self):
        msgs = self.read["messages"]
        middle = msgs[4]["id"]
        lines = watch.poll_once(FakeClient(self.read), self.chats(int(middle)))
        newer = [m for m in msgs if int(m["id"]) > int(middle)]
        self.assertEqual(len(lines), len(newer))
        for line, m in zip(lines, newer):
            self.assertIn("id=%s " % m["id"], line)

    def test_match_wakes_only_on_matching_text_and_seen_passes_the_rest(self):
        msgs = self.read["messages"]
        target = next(m for m in msgs if (m.get("text") or "").strip())
        word = (target["text"] or "").split()[0]
        pattern = watch.re.compile(watch.re.escape(word), watch.re.I)
        seen = {}
        lines = watch.poll_once(FakeClient(self.read), self.chats(0, match=watch.re.escape(word)), seen=seen)
        expect = [m for m in msgs if pattern.search(" ".join((m.get("text") or "").split()))]
        self.assertTrue(expect)
        self.assertLess(len(expect), len(msgs))
        self.assertEqual(len([l for l in lines if l.startswith("NEW ")]), len(expect))
        self.assertEqual(seen["helper-bot"], max(int(m["id"]) for m in msgs))
        again = watch.poll_once(FakeClient(self.read), self.chats(0, match=watch.re.escape(word)), seen=seen)
        self.assertEqual(again, [])

    def test_capped_read_says_so(self):
        n = len(self.read["messages"])
        lines = watch.poll_once(FakeClient(self.read), self.chats(0, max_messages=n))
        self.assertTrue(lines[-1].startswith("CAPPED helper-bot"))
        lines = watch.poll_once(FakeClient(self.read), self.chats(0, max_messages=n + 1))
        self.assertFalse(any(l.startswith("CAPPED") for l in lines))
        partial = dict(self.read, complete=False)
        lines = watch.poll_once(FakeClient(partial), self.chats(0, max_messages=n + 50))
        self.assertTrue(lines[-1].startswith("CAPPED helper-bot"), "an incomplete read under the cap")
        token = dict(self.read, next_page_token="aztm1:x")
        lines = watch.poll_once(FakeClient(token), self.chats(0, max_messages=n + 50))
        self.assertTrue(lines[-1].startswith("CAPPED helper-bot"), "a read with a next page")

    def test_example_keys_win_through_watchwire_example(self):
        ex = os.path.join(self.dir, "ex.json")
        with open(ex, "w") as f:
            json.dump({"chats": {"helper-bot": {"match": "zzz", "text_chars": 9}}}, f)
        old = os.environ.get("WATCHWIRE_EXAMPLE")
        os.environ["WATCHWIRE_EXAMPLE"] = ex
        try:
            o = watch.options({"chats": {"helper-bot": {"id": "x", "last_seen_ms": 7}}, "match": "aaa", "text_chars": 400})["helper-bot"]
        finally:
            if old is None:
                os.environ.pop("WATCHWIRE_EXAMPLE", None)
            else:
                os.environ["WATCHWIRE_EXAMPLE"] = old
        self.assertEqual((o["match"].pattern, o["text_chars"]), ("zzz", 9))

    def test_text_chars_and_options(self):
        o = watch.options({"chats": {"c": {"id": "x", "last_seen_ms": 0, "match": "deploy|R[0-9]{6}", "text_chars": 400, "max_messages": 200}}})["c"]
        self.assertTrue(o["match"].search("the DEPLOY is down"))
        self.assertEqual((o["text_chars"], o["max_messages"]), (400, 200))
        d = watch.options({"chats": {"c": {"id": "x", "last_seen_ms": 0}}})["c"]
        self.assertEqual((d["match"], d["text_chars"], d["max_messages"]), (None, 140, 20))

    def test_meeting_chat_unfiltered_and_bridge_filtered_in_one_poll(self):
        chats = watch.options({"chats": {
            "helper-bot": {"id": "m", "last_seen_ms": 0},
            "alpha": {"id": "b", "last_seen_ms": 0, "match": "deploy|item"}}})
        client = MultiClient({"m": [msg(10, "hello there")], "b": [msg(11, "nothing here"), msg(12, "DEPLOY down")]})
        news = [l for l in watch.poll_once(client, chats, seen={}) if l.startswith("NEW ")]
        self.assertEqual(len(news), 2)
        self.assertTrue(news[0].startswith("NEW helper-bot id=10 "), news[0])
        self.assertTrue(news[1].startswith("NEW alpha id=12 "), news[1])

    def test_per_chat_match_beats_top_level(self):
        chats = watch.options({"match": "zzz", "chats": {"alpha": {"id": "b", "last_seen_ms": 0, "match": "deploy"}}})
        self.assertEqual(chats["alpha"]["match"].pattern, "deploy")
        news = [l for l in watch.poll_once(MultiClient({"b": [msg(12, "DEPLOY down")]}), chats, seen={}) if l.startswith("NEW ")]
        self.assertEqual(len(news), 1)

    def test_example_per_chat_key_wins_by_name_and_cursor_stays_state(self):
        ex = os.path.join(self.dir, "ex.json")
        with open(ex, "w") as f:
            json.dump({"chats": {"alpha": {"id": "EX", "last_seen_ms": 99, "match": "example", "text_chars": 9},
                                 "beta": {"id": "EX2", "last_seen_ms": 0, "match": "x"}}}, f)
        state = {"chats": {"alpha": {"id": "b", "last_seen_ms": 500, "match": "state"}}}
        old = os.environ.get("WATCHWIRE_EXAMPLE")
        os.environ["WATCHWIRE_EXAMPLE"] = ex
        try:
            chats = watch.options(state)
        finally:
            if old is None:
                os.environ.pop("WATCHWIRE_EXAMPLE", None)
            else:
                os.environ["WATCHWIRE_EXAMPLE"] = old
        self.assertEqual(sorted(chats), ["alpha"])
        a = chats["alpha"]
        self.assertEqual((a["id"], a["last_seen_ms"], a["match"].pattern, a["text_chars"]), ("b", 500, "example", 9))

    def test_own_messages_never_wake_but_raise_seen(self):
        chats = watch.options({"chats": {"helper-bot": {"id": "m", "last_seen_ms": 0}}})
        mine = dict(msg(30, "my own post"), sender="Helper Bot")
        seen = {}
        lines = watch.poll_once(MultiClient({"m": [mine]}), chats, seen=seen, self_name="Helper Bot")
        self.assertEqual(lines, [])
        self.assertEqual(seen["helper-bot"], 30)
        other = msg(31, "operator asks")
        news = watch.poll_once(MultiClient({"m": [mine, other]}), watch.options(
            {"chats": {"helper-bot": {"id": "m", "last_seen_ms": 0}}}), seen={}, self_name="Helper Bot")
        self.assertEqual([l.split(" id=")[1].split(" ")[0] for l in news if l.startswith("NEW ")], ["31"])
        # Without a self name, the same message wakes the watch as before.
        self.assertEqual(len(watch.poll_once(MultiClient({"m": [mine]}), chats, seen={})), 1)

    def test_own_user_id_never_wakes_in_either_sender_shape(self):
        url = "https://chat.example.invalid/v1/users/ME/contacts/8:orgid:ABCDEF00-0000-4000-8000-000000000001"
        bot = dict(msg(40, "posted through the bot"), sender=url, sender_user_id=url)
        typed = dict(msg(41, "typed by hand"), sender="Alex Example", sender_user_id=url)
        other = dict(msg(42, "someone else"), sender="A Person",
                     sender_user_id="8:orgid:11111111-2222-3333-4444-555555555555")
        mine = watch.user_key("abcdef00-0000-4000-8000-000000000001")
        for shape in ([bot], [typed], [bot, typed]):
            seen = {}
            chats = watch.options({"chats": {"c": {"id": "m", "last_seen_ms": 0}}})
            self.assertEqual(watch.poll_once(MultiClient({"m": shape}), chats, seen=seen, self_ids={mine}), [])
            self.assertEqual(seen["c"], int(shape[-1]["id"]))
        chats = watch.options({"chats": {"c": {"id": "m", "last_seen_ms": 0}}})
        news = watch.poll_once(MultiClient({"m": [bot, typed, other]}), chats, seen={}, self_ids={mine})
        self.assertEqual([l.split(" id=")[1].split(" ")[0] for l in news if l.startswith("NEW ")], ["42"])
        # Without self ids, both own shapes wake the watch as before.
        self.assertEqual(len(watch.poll_once(MultiClient({"m": [bot, typed]}), chats, seen={})), 2)

    def test_include_system_is_passed_to_the_read(self):
        for keys, want in (({}, False), ({"include_system": False}, False), ({"include_system": True}, True)):
            client = FakeClient({"messages": [], "complete": True})
            watch.poll_once(client, watch.options({"chats": {"c": dict({"id": "m", "last_seen_ms": 0}, **keys)}}), seen={})
            self.assertIs(client.calls[0][1]["includeSystem"], want)

    def test_member_events_wake_with_a_member_line_even_when_match_is_set(self):
        for kind in ("AddMember", "DeleteMember", "MemberJoined", "MemberLeft"):
            m = dict(msg(50, "Ann joined"), type="ThreadActivity/" + kind)
            chats = watch.options({"chats": {"c": {"id": "m", "last_seen_ms": 0, "match": "zzz", "include_system": True}}})
            lines = watch.poll_once(MultiClient({"m": [m]}), chats, seen={})
            self.assertEqual(lines, ["MEMBER c id=50 ts=t type=ThreadActivity/%s :: Ann joined" % kind])

    def test_other_system_messages_never_wake_but_raise_seen(self):
        m = dict(msg(60, "topic changed"), type="ThreadActivity/TopicUpdate")
        chats = watch.options({"chats": {"c": {"id": "m", "last_seen_ms": 0, "include_system": True}}})
        seen = {}
        self.assertEqual(watch.poll_once(MultiClient({"m": [m]}), chats, seen=seen), [])
        self.assertEqual(seen["c"], 60)

    def flagged(self, msgs, flags, match=None, **top):
        chat = {"id": "m", "last_seen_ms": 0, "flags": flags}
        if match:
            chat["match"] = match
        chats = watch.options(dict({"chats": {"c": chat}}, **top))
        return watch.poll_once(MultiClient({"m": msgs}), chats, seen={})

    def test_a_flag_fires_on_each_part_alone_and_on_all_parts_together(self):
        m = dict(msg(70, "can you confirm?"), sender="Kim Example", sender_user_id="8:orgid:aaaaaaaa-0000-0000-0000-000000000001")
        self.assertEqual(self.flagged([m], [{"label": "PAM", "sender": "kim"}])[0], "FLAG PAM c id=70")
        self.assertEqual(self.flagged([m], [{"label": "ASK", "text": r"can you"}])[0], "FLAG ASK c id=70")
        self.assertEqual(self.flagged([m], [{"label": "BOTH", "sender": "kim", "text": r"can you"}])[0], "FLAG BOTH c id=70")
        self.assertFalse(any(l.startswith("FLAG") for l in self.flagged([m], [{"label": "NO", "sender": "kim", "text": "zzz"}])))

    def test_not_self_uses_operator_ids_without_hiding_the_operator(self):
        mine = dict(msg(71, "my order"), sender="Alex Example", sender_user_id=self.OP)
        theirs = dict(msg(72, "a reply"), sender="Larry", sender_user_id="8:orgid:aaaaaaaa-0000-0000-0000-000000000002")
        lines = self.flagged([mine, theirs], [{"label": "REPLY", "not_self": True}], operator_ids=[self.OP])
        self.assertEqual([l for l in lines if l.startswith("FLAG")], ["FLAG REPLY c id=72"])
        # The operator's own message still wakes as NEW: operator_ids only feed not_self.
        self.assertEqual([l.split(" id=")[1].split(" ")[0] for l in lines if l.startswith("NEW ")], ["71", "72"])

    def test_flag_lines_come_before_new_lines(self):
        a = dict(msg(73, "plain"), sender="X")
        b = dict(msg(74, "is it down?"), sender="Y")
        lines = self.flagged([a, b], [{"label": "ASK", "text": r"\?"}])
        self.assertEqual(lines[0], "FLAG ASK c id=74")
        self.assertTrue(all(l.startswith("NEW ") for l in lines[1:]))
        self.assertEqual(len(lines), 3)

    def test_a_flag_on_a_message_the_match_filters_out_prints_nothing(self):
        m = dict(msg(75, "can you look?"), sender="Kim Example")
        self.assertEqual(self.flagged([m], [{"label": "PAM", "sender": "kim"}], match="zzz"), [])

    def own_poll(self, msgs, own, last=0):
        chats = watch.options({"chats": {"c": {"id": "m", "last_seen_ms": last}}})
        return watch.poll_once(MultiClient({"m": msgs}), chats, seen={}, self_ids={watch.user_key(self.OP)}, own=own)

    def mine(self, i):
        return dict(msg(i, "order %d" % i), sender="Alex Example", sender_user_id=self.OP)

    def test_own_posts_alone_never_wake_then_precede_the_next_new_line_and_clear(self):
        own = {}
        self.assertEqual(self.own_poll([self.mine(80), self.mine(81)], own), [])
        lines = self.own_poll([dict(msg(82, "reply"), sender="Larry")], own, last=81)
        self.assertEqual([l.split(" id=")[0] for l in lines], ["OWN c", "OWN c", "NEW c"])
        self.assertEqual([l.split(" id=")[1].split(" ")[0] for l in lines], ["80", "81", "82"])
        self.assertEqual(own, {})
        again = self.own_poll([dict(msg(83, "more"), sender="Larry")], own, last=82)
        self.assertFalse(any(l.startswith("OWN") for l in again))

    def test_held_own_lines_are_capped(self):
        own = {}
        self.own_poll([self.mine(i) for i in range(100, 100 + watch.OWN_CAP + 3)], own)
        lines = self.own_poll([dict(msg(200, "reply"), sender="Larry")], own, last=199)
        self.assertEqual(lines[0], "OWN c ... 3 earlier own posts not shown")
        self.assertEqual(sum(l.startswith("OWN c id=") for l in lines), watch.OWN_CAP)
        self.assertIn("id=103 ", lines[1])

    def test_unmatched_message_raises_seen(self):
        chats = watch.options({"chats": {"alpha": {"id": "b", "last_seen_ms": 0, "match": "deploy"}}})
        seen = {}
        watch.poll_once(MultiClient({"b": [msg(11, "DEPLOY down"), msg(20, "nothing here")]}), chats, seen=seen)
        self.assertEqual(seen["alpha"], 20)

    def test_poll_once_never_writes_the_state_file(self):
        state = {"chats": {"helper-bot": {"id": "m", "last_seen_ms": 0}}}
        with open(self.state, "w") as f:
            json.dump(state, f)
        before = open(self.state, "rb").read()
        watch.poll_once(MultiClient({"m": [msg(3, "hello")]}), watch.options(state), seen={})
        self.assertEqual(open(self.state, "rb").read(), before)

    def two_chats(self):
        return watch.options({"chats": {"alpha": {"id": "a", "last_seen_ms": 0},
                                        "beta": {"id": "b", "last_seen_ms": 0}}})

    def test_chat_gap_sleeps_once_per_chat(self):
        store = {"a": [msg(1, "one")], "b": [msg(2, "two")]}
        with mock.patch.object(watch.time, "sleep") as sleep:
            watch.poll_once(MultiClient(store), self.two_chats(), seen={}, gap=0.25)
        self.assertEqual(sleep.call_args_list, [mock.call(0.25), mock.call(0.25)])

    def test_chat_gap_zero_never_sleeps(self):
        store = {"a": [msg(1, "one")], "b": [msg(2, "two")]}
        with mock.patch.object(watch.time, "sleep") as sleep:
            watch.poll_once(MultiClient(store), self.two_chats(), seen={}, gap=0)
        sleep.assert_not_called()


class NoiseTests(unittest.TestCase):
    """Agent posts are skipped by default, and the same text within 30 min wakes once."""
    MIN = 60 * 1000

    def opts(self, **keys):
        return watch.options({"chats": {"c": dict({"id": "C", "last_seen_ms": 0}, **keys)}})

    def run_poll(self, msgs, recent=None, **keys):
        return watch.poll_once(MultiClient({"C": msgs}), self.opts(**keys), gap=0, recent=recent)

    def test_agent_posts_skipped_by_default(self):
        lines = self.run_poll([msg(1, "[helper-bot] Status: done"), msg(2, "🤖 web: here"),
                               msg(3, "[web-team] note"), msg(4, "[ Planners ] real"), msg(5, "hi"),
                               msg(6, "[urgent] site down"), msg(7, "[p1] checkout"), msg(8, "[1] one")])
        self.assertEqual([l.split(" :: ")[1] for l in lines],
                         ["[ Planners ] real", "hi", "[urgent] site down", "[p1] checkout", "[1] one"])

    def test_a_tag_with_no_hyphen_is_an_agent_s_only_when_named(self):
        posts = [msg(1, "[robot] done"), msg(2, "[helper] done"), msg(3, "[robots] hi")]
        self.assertEqual(len(self.run_poll(posts)), 3)
        with mock.patch.dict(os.environ, {"WATCHWIRE_AGENT_TAGS": " robot, ,helper"}):
            lines = self.run_poll(posts)
            self.assertEqual(len(self.run_poll(posts, agent_posts=True)), 3)
        self.assertEqual([l.split(" :: ")[1] for l in lines], ["[robots] hi"])

    def test_a_hyphenated_tag_with_a_capital_is_an_agent_s_only_when_named(self):
        # The built-in pattern is lower-case on purpose: a person's "[FOLLOW-UP]" must never be passed over.
        posts = [msg(1, "[Helper-Bot] done"), msg(2, "[FOLLOW-UP] please read")]
        self.assertEqual(len(self.run_poll(posts)), 2)
        with mock.patch.dict(os.environ, {"WATCHWIRE_AGENT_TAGS": "Helper-Bot"}):
            lines = self.run_poll(posts)
        self.assertEqual([l.split(" :: ")[1] for l in lines], ["[FOLLOW-UP] please read"])

    def test_agent_posts_kept_when_asked(self):
        lines = self.run_poll([msg(1, "[helper-bot] Status: done")], agent_posts=True)
        self.assertEqual(len(lines), 1)

    def test_skip_openings_passes_over_posts_that_open_with_one(self):
        posts = [msg(1, "[routing] done"), msg(2, "  [routing]\n second"), msg(3, "ask [routing] to look"),
                 msg(4, "[Routing] other case"), msg(5, "FYI  team: noon"), msg(6, "a.c opens"), msg(7, "abc opens")]
        lines = self.run_poll(posts, skip_openings=["[routing] ", "FYI \n team:", "a.c"])
        self.assertEqual([l.split(" :: ")[1] for l in lines],
                         ["ask [routing] to look", "[Routing] other case", "abc opens"])
        self.assertEqual(len(self.run_poll(posts)), 7)
        self.assertEqual(len(self.run_poll(posts, skip_openings=[])), 7)

    def test_skip_openings_holds_when_agent_posts_is_true(self):
        lines = self.run_poll([msg(1, "[web-team] mine"), msg(2, "[docs-team] theirs")],
                              agent_posts=True, skip_openings=["[web-team]"])
        self.assertEqual([l.split(" :: ")[1] for l in lines], ["[docs-team] theirs"])

    def test_a_skipped_opening_is_seen_and_never_read_again(self):
        seen = {}
        watch.poll_once(MultiClient({"C": [msg(5, "[routing] done")]}), self.opts(skip_openings=["[routing]"]),
                        seen=seen, gap=0)
        self.assertEqual(list(seen.values()), [5])

    def test_a_cut_text_says_how_much_is_missing(self):
        lines = self.run_poll([msg(1, "abcdef"), msg(2, "abcde")], text_chars=5)
        self.assertEqual([l.split(" :: ")[1] for l in lines], ["abcde [cut: 1 more characters]", "abcde"])

    def test_repeat_within_window_wakes_once(self):
        recent = {}
        lines = self.run_poll([msg(1, "deploy?"), msg(1 + 29 * self.MIN, "deploy?"),
                               msg(2 + 29 * self.MIN, "other")], recent=recent)
        self.assertEqual([l.split(" :: ")[1] for l in lines], ["deploy?", "other"])

    def test_repeat_after_window_wakes_again(self):
        lines = self.run_poll([msg(1, "deploy?"), msg(1 + 30 * self.MIN, "deploy?")], recent={})
        self.assertEqual(len(lines), 2)

    def test_repeat_held_across_polls(self):
        recent = {}
        self.run_poll([msg(1, "deploy?")], recent=recent)
        lines = self.run_poll([msg(5 * self.MIN, "deploy?")], recent=recent)
        self.assertEqual(lines, [])

    def test_short_text_and_no_recent_never_deduped(self):
        self.assertEqual(len(self.run_poll([msg(1, ""), msg(2, "")], recent={})), 2)
        self.assertEqual(len(self.run_poll([msg(1, "ok"), msg(2, "ok")], recent={})), 2)
        self.assertEqual(len(self.run_poll([msg(1, "deploy?"), msg(2, "deploy?")])), 2)

    def test_steady_repeat_wakes_every_window(self):
        times = [1 + k * 20 * self.MIN for k in range(4)]
        lines = self.run_poll([msg(t, "deploy?") for t in times], recent={})
        self.assertEqual([l.split(" ")[2] for l in lines], ["id=%d" % times[0], "id=%d" % times[2]])

    def test_newest_first_read_wakes_once(self):
        recent = {}
        lines = self.run_poll([msg(2 + 5 * self.MIN, "deploy?"), msg(1, "deploy?")], recent=recent)
        self.assertEqual(len(lines), 1)
        self.assertEqual(recent["c"]["deploy?"], 2 + 5 * self.MIN)


if __name__ == "__main__":
    unittest.main()


class ChatTargetTests(unittest.TestCase):
    """watch_add refuses a chat target the poller could not parse or would run unbounded."""

    def test_good_target_passes(self):
        watch.check_target({"id": "19:x", "match": "deploy|down", "text_chars": 400, "max_messages": 200,
                            "poll_seconds": 120, "include_system": True, "agent_posts": False,
                            "operator_ids": ["8:orgid:abc"], "skip_openings": ["[routing]"] * 19 + ["x" * 64],
                            "flags": [{"label": "op", "sender": "Shell", "text": "help", "not_self": True}]})

    def test_bad_targets_are_refused(self):
        cases = [{"id": ""}, {"id": 5}, {"id": "c", "match": "("}, {"id": "c", "match": "(a+)+$"},
                 {"id": "c", "match": ""}, {"id": "c", "match": "a" * 300},
                 {"id": "c", "text_chars": "x"}, {"id": "c", "text_chars": 0},
                 {"id": "c", "text_chars": True}, {"id": "c", "max_messages": 0},
                 {"id": "c", "max_messages": 201}, {"id": "c", "poll_seconds": "x"},
                 {"id": "c", "poll_seconds": 5}, {"id": "c", "include_system": "yes"},
                 {"id": "c", "agent_posts": 1}, {"id": "c", "operator_ids": "o1"},
                 {"id": "c", "operator_ids": [""]}, {"id": "c", "skip_openings": "[routing]"},
                 {"id": "c", "skip_openings": [""]}, {"id": "c", "skip_openings": [" \n"]},
                 {"id": "c", "skip_openings": [5]}, {"id": "c", "skip_openings": ["x" * 65]},
                 {"id": "c", "skip_openings": ["x"] * 21}, {"id": "c", "flags": {}},
                 {"id": "c", "flags": [{}]}, {"id": "c", "flags": [{"label": "a b"}]},
                 {"id": "c", "flags": [{"label": "a", "text": "("}]},
                 {"id": "c", "flags": [{"label": "a", "sender": "(x*)*y"}]},
                 {"id": "c", "flags": [{"label": "a", "extra": 1}]},
                 {"id": "c", "flags": [{"label": "a", "not_self": "yes"}]},
                 {"id": "c", "flags": [{"label": "a"}] * 21}]
        for target in cases:
            with self.subTest(target=target), self.assertRaises(ValueError):
                watch.check_target(target)


@pytest.mark.real_regex_limit
class BoundedChatRegexTests(unittest.TestCase):
    """A chat regex that backtracks on a crafted message is cut off; the poll goes on."""

    BAD = "(a|aa)+$"
    TEXT = "a" * 40 + "!"

    def chat(self, **extra):
        cfg = {"id": "m", "last_seen_ms": 0}
        cfg.update(extra)
        return watch.options({"chats": {"c": cfg}})

    def test_match_that_backtracks_is_cut_off_and_the_next_message_still_wakes(self):
        client = FakeClient({"messages": [msg(1, self.TEXT), msg(2, "aa")]})
        # 0.5 s proves the cut-off. The search that must succeed gets 30 s, so a busy host cannot cut that one off.
        limits = []

        def search(pattern, text):
            limits.append(0.5 if self.TEXT in text else 30)
            return checks.bounded_search(pattern, text, limits[-1])

        started = time.monotonic()
        with mock.patch.object(watch, "bounded_search", search):
            lines = watch.poll_once(client, self.chat(match=self.BAD), gap=0)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(limits, [0.5, 30])
        self.assertEqual([l for l in lines if l.startswith("NEW ")],
                         ["NEW c id=2 ts=t type=RichText/Html from=s :: aa"])

    def test_flag_text_that_backtracks_is_cut_off(self):
        client = FakeClient({"messages": [msg(1, self.TEXT)]})
        started = time.monotonic()
        # Only the cut-off is under test here, so a 0.5 s bound proves it as well as 2 s.
        defaults = list(checks.bounded_search.__defaults__)
        defaults[0] = 0.5
        with mock.patch.object(checks.bounded_search, "__defaults__", tuple(defaults)):
            lines = watch.poll_once(client, self.chat(flags=[{"label": "x", "text": self.BAD}]), gap=0)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual([l for l in lines if l.startswith("FLAG ")], [])
        self.assertEqual(len([l for l in lines if l.startswith("NEW ")]), 1)

    def test_match_stays_case_insensitive(self):
        client = FakeClient({"messages": [msg(1, "the DEPLOY is down")]})
        lines = watch.poll_once(client, self.chat(match="deploy"), gap=0)
        self.assertEqual(len(lines), 1)
