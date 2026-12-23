"""Digest tests: the mask rules and the wake body from one watch poll's report lines. No network, no whisper."""
import unittest
from watchwire_mcp import digest


class WatchHeaderUnmaskedTests(unittest.TestCase):
    def test_a_crashlytics_watch_line_passes_through_unmasked(self):
        line = "NEW crash-x src=crashlytics :: new top issue on app: T (aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1)"
        body, _, _, _ = digest.digest(line, [], None, None)
        self.assertEqual(body.splitlines()[-1], line)
        self.assertEqual(digest.mask(line), line)

    def test_a_watch_line_keeps_its_head_but_masks_a_token_in_its_text(self):
        token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
        out = digest.mask("NEW w1 src=github :: PR 5 comment: token " + token)
        self.assertTrue(out.startswith("NEW w1 src=github :: PR 5 comment: token "), out)
        self.assertNotIn(token, out)
        self.assertIn("[masked 40 chars]", out)

    def test_a_chat_new_line_with_a_32_hex_run_is_still_masked(self):
        out = digest.mask("NEW chat id=6 ts=t type=x from=Ann :: key aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1")
        self.assertNotIn("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1", out)
        self.assertIn("[masked 32 chars]", out)

    def test_a_watch_header_with_extra_words_or_a_bad_source_stays_masked(self):
        for head in ("NEW crash-x src=crashlytics extra", "NEW crash-x src=Crash", "NEW crash-x src=9crash"):
            out = digest.mask(head + " :: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1")
            self.assertIn("[masked 32 chars]", out, head)

    def test_a_stopped_watch_line_with_a_32_hex_run_is_still_masked(self):
        out = digest.mask("STOPPED w1 src=x :: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1")
        self.assertNotIn("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1", out)
        self.assertIn("[masked 32 chars]", out)


class RelayTests(unittest.TestCase):
    def test_mask_without_separator_returns_line_unchanged(self):
        line = "CAPPED chat: 50 messages 0123456789abcdef0123456789abcdef"
        self.assertEqual(digest.mask(line), line)

    def test_a_headerless_unknown_line_is_masked_in_full(self):
        self.assertEqual(digest.mask("0123456789abcdef0123456789abcdef"), "[masked 32 chars]")

    def test_a_key_cut_short_before_the_cut_mark_is_masked(self):
        from watchwire_mcp import digest as d
        mark = d.CUT % 212
        out = d.mask("NEW w id=1 ts= type=text from=Sam :: key " + "a1" * 10 + mark)
        self.assertEqual(out.split(" :: ")[1], "key [masked 20 chars]" + mark)
        self.assertEqual(d.mask("NEW w id=1 :: plain words" + mark).split(" :: ")[1], "plain words" + mark)

    def test_a_key_cut_short_at_the_end_is_masked(self):
        out = digest.mask("NEW chat id=6 ts=t type=x from=Ann :: key a1b2c3d4e5f6a7b8c9d0")
        self.assertNotIn("a1b2c3d4e5f6a7b8c9d0", out)

    def test_closed_stopped_and_expired_only_output_is_a_wake(self):
        for line in ["CLOSED w1 src=fakea :: record closed; watch ended",
                     "STOPPED w1 src=fakea :: unknown source",
                     "EXPIRED w1 src=fakea :: watch ended at its end time"]:
            body, cursors, _, _ = digest.digest(line + "\nCURSOR w1 abc", [], None, None)
            self.assertIsNotNone(body, line)
            self.assertEqual(cursors, [["CURSOR", "w1", "abc"]])


if __name__ == "__main__":
    unittest.main()
