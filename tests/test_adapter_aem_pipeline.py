"""aem_pipeline adapter tests: a fake call and trimmed inline samples; the engine end to end. No network."""
import json, unittest
from watchwire_mcp.adapters import aem_pipeline as a
from watchwire_mcp import engine


TARGET = {"program": "100001", "pipeline": "20000001"}
SAMPLE = {
    "execution_id": "3000001",
    "status": "FINISHED",
    "terminal": True,
    "trigger": "ON_COMMIT",
    "createdAt": "2030-01-01T00:00:00.000+0000",
    "finishedAt": "2030-01-01T01:00:00.000+0000",
    "steps": [
        {"phaseId": "4000001", "stepId": "50000001", "action": "validate", "status": "FINISHED"},
        {"phaseId": "4000002", "stepId": "50000002", "action": "build", "status": "FINISHED"},
        {"phaseId": "4000003", "stepId": "50000003", "action": "uiTest", "status": "INCOMPLETE"},
    ],
    "failed_step_log_tail": None,
    "failed_step_log_error": None,
    "waiting_steps": [],
}
SNAP = {"ref": "20000001", "execution": "3000001", "status": "FINISHED", "trigger": "ON_COMMIT",
        "failed_step": None, "closed": False}


def fake(rec):
    return lambda tool, args: rec


class AemPipelineAdapterTests(unittest.TestCase):

    def test_constants(self):
        self.assertEqual(a.SOURCE, "aem_pipeline")
        self.assertEqual(a.MOUNT, "aem-cloud-mcp")
        self.assertEqual(a.MIN_POLL, 60)
        self.assertGreaterEqual(a.MIN_POLL, 60)

    def test_snapshot_passes_exact_tool_and_args(self):
        calls = []

        def call(tool, args):
            calls.append((tool, args))
            return dict(SAMPLE)

        a.snapshot(call, TARGET)
        self.assertEqual(calls, [("aemc_pipeline_watch",
                                  {"program_id": "100001", "pipeline_id": "20000001", "wait_seconds": 0})])

    def test_snapshot_of_live_sample(self):
        snap = a.snapshot(fake(SAMPLE), TARGET)
        self.assertEqual(snap, SNAP)
        self.assertEqual(json.loads(json.dumps(snap)), snap)

    def test_failed_step_is_first_failed_or_error(self):
        failed = dict(SAMPLE, status="FAILED", steps=[
            {"action": "build", "status": "FINISHED"},
            {"action": "deploy", "status": "FAILED"},
            {"action": "uiTest", "status": "ERROR"},
        ])
        self.assertEqual(a.snapshot(fake(failed), TARGET)["failed_step"], "deploy")
        errored = dict(SAMPLE, steps=[{"action": "uiTest", "status": "ERROR"}])
        self.assertEqual(a.snapshot(fake(errored), TARGET)["failed_step"], "uiTest")

    def test_diff_of_snapshot_with_itself_is_empty(self):
        self.assertEqual(a.diff(SNAP, SNAP), [])

    def test_diff_new_execution_started(self):
        new = dict(SNAP, execution="3000002", status="RUNNING", trigger="MANUAL")
        self.assertEqual(a.diff(SNAP, new),
                         ["pipeline 20000001 run 3000002 started (MANUAL), RUNNING"])

    def test_diff_status_change_same_execution(self):
        new = dict(SNAP, status="RUNNING")
        self.assertEqual(a.diff(SNAP, new),
                         ["pipeline 20000001 run 3000001: FINISHED → RUNNING"])

    def test_diff_status_change_names_failed_step(self):
        old = dict(SNAP, status="RUNNING")
        new = dict(SNAP, status="FAILED", failed_step="build")
        self.assertEqual(a.diff(old, new),
                         ["pipeline 20000001 run 3000001: RUNNING → FAILED at step build"])

    def test_diff_keeps_change_made_by_operator(self):
        rec = dict(SAMPLE, status="RUNNING", actor={"name": "Alex Example", "id": "alex.example"})
        new = a.snapshot(fake(rec), TARGET)
        self.assertEqual(a.diff(SNAP, new),
                         ["pipeline 20000001 run 3000001: FINISHED → RUNNING"])

    def test_record_not_found_raises(self):
        with self.assertRaises(ValueError) as ctx:
            a.snapshot(fake({"error": "no such pipeline"}), TARGET)
        self.assertTrue(str(ctx.exception).startswith("aem_pipeline: record not found: "))

    def test_engine_emits_new_line(self):
        changed = dict(SAMPLE, status="FAILED", steps=[{"action": "build", "status": "FAILED"}])
        watches = {"w1": {"source": "aem_pipeline", "target": TARGET, "cursor": SNAP}}
        lines, cursors = engine.poll_watches(watches, lambda adapter: fake(changed), 1000, {})
        self.assertIn("NEW w1 src=aem_pipeline :: pipeline 20000001 run 3000001: FINISHED → FAILED at step build",
                      lines)
        self.assertEqual(len(cursors), 1)


if __name__ == "__main__":
    unittest.main()
