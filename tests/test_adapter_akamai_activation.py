"""akamai_activation adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import copy, json, unittest
from watchwire_mcp.adapters import akamai_activation as a
from watchwire_mcp import engine


TARGET = {"property": "prp_100001", "network": ""}

# Trimmed to the shape of a papi_list_activations answer (three items, notes dropped).
SAMPLE = {
    "propertyId": "prp_100001",
    "network": "ALL",
    "totalActivations": 10,
    "returned": 3,
    "activations": {
        "items": [
            {"activationId": "atv_20000003", "propertyVersion": 2, "network": "STAGING",
             "status": "ACTIVE", "submitDate": "2030-01-02T00:00:00Z", "activatedBy": None},
            {"activationId": "atv_20000002", "propertyVersion": 1, "network": "PRODUCTION",
             "status": "ACTIVE", "submitDate": "2030-01-01T01:00:00Z", "activatedBy": None},
            {"activationId": "atv_20000001", "propertyVersion": 1, "network": "STAGING",
             "status": "ACTIVE", "submitDate": "2030-01-01T00:00:00Z", "activatedBy": None},
        ]
    },
}

SNAP = {
    "ref": "prp_100001",
    "activations": {
        "atv_20000003": {"v": 2, "net": "STAGING", "status": "ACTIVE"},
        "atv_20000002": {"v": 1, "net": "PRODUCTION", "status": "ACTIVE"},
        "atv_20000001": {"v": 1, "net": "STAGING", "status": "ACTIVE"},
    },
    "closed": False,
}


class FakeCall:
    """Records each (tool, args) and returns a fixed result."""

    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return copy.deepcopy(self.result)


def snap_with(result):
    return a.snapshot(FakeCall(result), TARGET)


class ModuleContract(unittest.TestCase):
    def test_source_mount_and_min_poll(self):
        self.assertEqual(a.SOURCE, "akamai_activation")
        self.assertEqual(a.MOUNT, "akamai-mcp")
        self.assertEqual(a.MIN_POLL, 60)
        self.assertGreaterEqual(a.MIN_POLL, 60)


class Snapshot(unittest.TestCase):
    def test_calls_papi_list_activations_with_exact_args(self):
        call = FakeCall(SAMPLE)
        a.snapshot(call, TARGET)
        self.assertEqual(call.calls, [("papi_list_activations",
                                       {"property_id": "prp_100001", "network": "", "limit": 10})])

    def test_trimmed_live_sample_gives_expected_dict_and_survives_json(self):
        snap = snap_with(SAMPLE)
        self.assertEqual(snap, SNAP)
        self.assertEqual(json.loads(json.dumps(snap)), SNAP)

    def test_record_not_found_raises_value_error(self):
        with self.assertRaises(ValueError) as cm:
            snap_with({})
        self.assertEqual(str(cm.exception), "akamai_activation: record not found: %s" % (TARGET,))


class Diff(unittest.TestCase):
    def test_snapshot_against_itself_is_empty(self):
        self.assertEqual(a.diff(SNAP, SNAP), [])

    def test_new_activation_gives_one_line(self):
        new = copy.deepcopy(SNAP)
        new["activations"]["atv_99"] = {"v": 3, "net": "PRODUCTION", "status": "ACTIVE"}
        self.assertEqual(a.diff(SNAP, new),
                         ["prp_100001 v3 to PRODUCTION: ACTIVE (activation atv_99)"])

    def test_status_change_gives_one_line(self):
        new = copy.deepcopy(SNAP)
        new["activations"]["atv_20000002"]["status"] = "DEACTIVATED"
        self.assertEqual(a.diff(SNAP, new),
                         ["prp_100001 activation atv_20000002 v1 PRODUCTION: ACTIVE → DEACTIVATED"])

    def test_operator_change_still_gives_its_line(self):
        result = copy.deepcopy(SAMPLE)
        result["activations"]["items"][1]["activatedBy"] = "Alex Example"
        result["activations"]["items"][1]["status"] = "DEACTIVATED"
        self.assertEqual(a.diff(SNAP, snap_with(result)),
                         ["prp_100001 activation atv_20000002 v1 PRODUCTION: ACTIVE → DEACTIVATED"])


class EngineEndToEnd(unittest.TestCase):
    def test_armed_cursor_and_changed_snapshot_give_new_line(self):
        watches = {"w1": {"source": "akamai_activation", "target": TARGET, "cursor": SNAP,
                          "closed": False, "stopped": None, "owner": None}}
        result = copy.deepcopy(SAMPLE)
        result["activations"]["items"].insert(0, {"activationId": "atv_99", "propertyVersion": 3,
                                                  "network": "PRODUCTION", "status": "ACTIVE",
                                                  "submitDate": "2026-12-04T09:00:00Z"})
        lines, cursors = engine.poll_watches(watches, lambda adapter: FakeCall(result), 1000, {})
        self.assertEqual(lines, ["NEW w1 src=akamai_activation :: "
                                 "prp_100001 v3 to PRODUCTION: ACTIVE (activation atv_99)"])
        self.assertEqual(len(cursors), 1)


if __name__ == "__main__":
    unittest.main()
