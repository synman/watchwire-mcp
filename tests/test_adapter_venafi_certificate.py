"""venafi_certificate adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import json, unittest
from watchwire_mcp.adapters import venafi_certificate as a
from watchwire_mcp import engine


CERT_ID = "{00000000-0000-4000-8000-000000000002}"
OTHER_ID = "{00000000-0000-4000-8000-0000000000ff}"
QUERY = "www.example.com"
TARGET = {"query": QUERY, "id": CERT_ID, "warn_days": 30}
VALID_TO = "2027-03-18T23:59:59Z"
RENEWED_TO = "2028-01-01T23:59:59Z"


def row(**kw):
    """A find row in the shape of a real answer: the www.example.com certificate."""
    base = {"id": CERT_ID, "name": "www.example.com", "validTo": VALID_TO, "daysToExpire": 104,
            "currentVaultId": 600001, "isExpired": False, "contact": ["AD+EXAMPLE:Example Team"]}
    base.update(kw)
    return base


def find(*rows):
    return {"data": {"rows": list(rows)}}


class Recorder:
    """A fake call that records each tool call and answers with a fixed result."""

    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return self.result


def snap(**kw):
    base = {"ref": "www.example.com", "name": "www.example.com", "valid_to": VALID_TO, "vault": 600001,
            "expired": False, "near": False, "warn_days": 30, "closed": False}
    base.update(kw)
    return base


class ConstantsTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(a.SOURCE, "venafi_certificate")
        self.assertEqual(a.MOUNT, "venafi-mcp")
        self.assertEqual(a.MIN_POLL, 900)
        self.assertGreaterEqual(a.MIN_POLL, 60)


class SnapshotTest(unittest.TestCase):
    def test_reads_through_find_certificates(self):
        call = Recorder(find(row()))
        a.snapshot(call, TARGET)
        self.assertEqual(call.calls, [("venafi_find_certificates",
                                       {"params": {"query": QUERY, "response_format": "json"}})])

    def test_trimmed_live_sample_gives_expected_dict(self):
        s = a.snapshot(Recorder(find(row())), TARGET)
        self.assertEqual(s, snap())
        self.assertEqual(json.loads(json.dumps(s)), s)

    def test_rows_at_top_level_when_no_data(self):
        self.assertEqual(a.snapshot(Recorder({"rows": [row()]}), TARGET), snap())

    def test_picks_row_by_id(self):
        other = row(id=OTHER_ID, name="other.example.com", currentVaultId=1)
        self.assertEqual(a.snapshot(Recorder(find(other, row())), TARGET)["name"], "www.example.com")

    def test_near_within_warn_days_and_not_expired(self):
        self.assertTrue(a.snapshot(Recorder(find(row(daysToExpire=30))), TARGET)["near"])
        self.assertFalse(a.snapshot(Recorder(find(row(daysToExpire=31))), TARGET)["near"])

    def test_expired_is_not_near(self):
        s = a.snapshot(Recorder(find(row(daysToExpire=0, isExpired=True))), TARGET)
        self.assertTrue(s["expired"])
        self.assertFalse(s["near"])

    def test_warn_days_defaults_to_30(self):
        s = a.snapshot(Recorder(find(row(daysToExpire=20))), {"query": QUERY, "id": CERT_ID})
        self.assertEqual(s["warn_days"], 30)
        self.assertTrue(s["near"])

    def test_record_not_found_raises(self):
        with self.assertRaisesRegex(ValueError, "venafi_certificate: record not found: " + OTHER_ID):
            a.snapshot(Recorder(find(row())), {"query": QUERY, "id": OTHER_ID})


class DiffTest(unittest.TestCase):
    def test_same_snapshot_gives_no_lines(self):
        self.assertEqual(a.diff(snap(), snap()), [])

    def test_vault_change_gives_renewed_line(self):
        new = snap(vault=700000, valid_to=RENEWED_TO)
        self.assertEqual(a.diff(snap(), new), ["www.example.com renewed, valid to " + RENEWED_TO])

    def test_renewal_gives_only_the_renewed_line(self):
        new = snap(vault=700000, valid_to=RENEWED_TO)
        self.assertEqual(len(a.diff(snap(), new)), 1)

    def test_valid_to_change_gives_arrow_line(self):
        new = snap(valid_to=RENEWED_TO)
        self.assertEqual(a.diff(snap(), new), ["www.example.com valid to: %s → %s" % (VALID_TO, RENEWED_TO)])

    def test_near_turning_true_gives_warning_line(self):
        new = snap(near=True)
        self.assertEqual(a.diff(snap(), new), ["www.example.com expires within 30 days (%s)" % VALID_TO])

    def test_expired_turning_true_gives_expired_line(self):
        new = snap(expired=True, near=False)
        self.assertEqual(a.diff(snap(near=True), new), ["www.example.com expired"])

    def test_operator_named_change_keeps_its_line(self):
        # Venafi rows carry no actor field and diff has no author filter: a renewal whose row names the operator still reports.
        old = a.snapshot(Recorder(find(row())), TARGET)
        new = a.snapshot(Recorder(find(row(contact=["Alex Example"], currentVaultId=700000, validTo=RENEWED_TO))),
                         TARGET)
        self.assertEqual(a.diff(old, new), ["www.example.com renewed, valid to " + RENEWED_TO])


class EngineTest(unittest.TestCase):
    def test_engine_emits_new_line_for_changed_snapshot(self):
        watches = {"w1": {"source": "venafi_certificate", "target": TARGET, "owner": None, "expires": None,
                          "cursor": snap(), "closed": False, "stopped": None}}
        call = Recorder(find(row(currentVaultId=700000, validTo=RENEWED_TO)))
        lines, _ = engine.poll_watches(watches, lambda adapter: call, now=1000, last={})
        self.assertEqual(lines, ["NEW w1 src=venafi_certificate :: www.example.com renewed, valid to " + RENEWED_TO])


if __name__ == "__main__":
    unittest.main()
