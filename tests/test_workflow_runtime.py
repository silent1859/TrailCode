from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from workflow_runtime import run_workflow


class WorkflowResumeTest(unittest.TestCase):
    def test_reuses_finished_audits_after_another_branch_fails(self):
        finding = {
            "path": "demo.py", "line": 1, "severity": "medium",
            "title": "Lost result", "reason": "The function now returns None.",
        }
        changes = {"changes": "@@ -1 +1 @@\n-return result\n+return None"}
        started = Barrier(3, timeout=5)

        def fail_compatibility(prompt, schema):
            started.wait()
            if "兼容性" in prompt:
                raise ConnectionError("Simulated model failure")
            return {"findings": [{**finding, "triggers": [{"condition": "calling the function", "actual": "None", "expected": "result"}]}]
                    if "功能错误" in prompt else []}

        def run_missing_step(prompt, schema):
            if "groups" in schema["properties"]:
                return {"groups": [{"candidate_ids": ["candidate-001"], "status": "unverified", "finding": finding,
                                    "root_cause": "Unknown without file context", "explanation": "Headerless diff cannot establish this location.",
                                    "triggers": [{"trigger_ids": ["trigger-001-01"], "status": "unverified",
                                                  "explanation": "Headerless diff cannot establish this location.", "evidence": []}]}]}
            self.assertIn("兼容性", prompt)
            return {"findings": []}

        with TemporaryDirectory() as workspace:
            first = run_workflow(workspace, fail_compatibility, "offline", name="review-changes", args=changes)
            self.assertEqual(first["status"], "failed")
            self.assertEqual(first["model_calls"], 3)

            resumed = run_workflow(workspace, run_missing_step, "offline", name="review-changes",
                                   resume_from_run_id=first["run_id"])

        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["cached_steps"], 2)
        self.assertEqual(resumed["model_calls"], 2)
        self.assertEqual(resumed["result"]["findings"], [])
        self.assertEqual(resumed["result"]["unverified_findings"], [finding])
