from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from review_workflow import (AUDIT_OUTPUT_TOKENS, AUDIT_SCHEMA, BATCH_OUTPUT_TOKENS, DIMENSIONS, FINDINGS_SCHEMA, RECONCILIATION_SCHEMA,
                             diff_lines, validate_reconciliation)
from schema_validation import validate
from workflow_runtime import model_step, run_workflow


DIFF = ("diff --git a/items.py b/items.py\n--- a/items.py\n+++ b/items.py\n@@ -1,2 +1,2 @@\n"
        " def first_or_none(items):\n-    return items[0] if items else None\n+    return items[0]\n")
FINDING = {"path": "items.py", "line": 2, "severity": "high", "title": "Empty input raises",
           "reason": "Removing the guard changes empty input from None to IndexError."}


def audited(finding, triggers=None):
    return deepcopy(finding) if "triggers" in finding else {
        **deepcopy(finding), "triggers": deepcopy(triggers if triggers is not None else [
            {"condition": "empty sequence", "actual": "IndexError", "expected": "None"}])}


def trigger(ids, condition="empty sequence", actual="IndexError", expected="None", *, status="confirmed"):
    return {"trigger_ids": [f"trigger-{ident.rsplit('-', 1)[-1]}-01" for ident in ids],
            "status": status, "explanation": "Compare the condition with the visible code.",
            "evidence": [{"path": "items.py", "line": 2, "quote": "return items[0]"}] if status == "confirmed" else []}


def group(ids, *, status="confirmed", finding=None, triggers=None, root_cause="Removed the input guard"):
    return {"candidate_ids": ids, "status": status, "finding": deepcopy(finding or FINDING),
            "root_cause": root_cause, "explanation": "Compare the visible old and new behavior.",
            "triggers": triggers if triggers is not None else [trigger(ids, status=status)]}


def candidate(index, finding=None):
    return {"candidate_id": f"candidate-{index:03}", "dimension": DIMENSIONS[min(index - 1, 2)][0],
            "finding": deepcopy(finding or FINDING), "triggers": [
                {"trigger_id": f"trigger-{index:03}-01", "condition": "empty sequence", "actual": "IndexError", "expected": "None"}]}


class WorkflowReconciliationTest(unittest.TestCase):
    def runner(self, audits, resolution, calls=None):
        def execute(prompt, schema):
            if calls is not None:
                calls.append((prompt, schema))
            if schema == RECONCILIATION_SCHEMA:
                return deepcopy(resolution)
            index = next(index for index, (_, focus) in enumerate(DIMENSIONS) if focus in prompt)
            return {"findings": [audited(finding) for finding in audits[index]]}
        return execute

    def test_one_batch_merges_different_titles_and_preserves_distinct_triggers(self):
        ids = [f"candidate-{index:03}" for index in range(1, 5)]
        findings = [dict(FINDING, title=title) for title in ("Empty list", "Empty sequence", "No guard", "None input")]
        resolution = {"groups": [group(ids, triggers=[trigger(ids[:3]), trigger(ids[3:], "None", "TypeError")])]}
        calls = []
        with TemporaryDirectory() as workspace:
            none_finding = audited(findings[3], [{"condition": "None", "actual": "TypeError", "expected": "None"}])
            result = run_workflow(workspace, self.runner([findings[:2], findings[2:3], [none_finding]], resolution, calls),
                                  "offline", name="review-changes", args={"changes": DIFF})
        report = result["result"]
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_calls"], 4)
        self.assertEqual([item["candidate_id"] for item in report["candidates"]], ids)
        self.assertEqual([item["dimension"] for item in report["candidates"]], ["correctness", "correctness", "compatibility", "tests"])
        self.assertEqual([item["finding"] for item in report["candidates"]], findings)
        self.assertEqual(len(report["findings"]), 1)
        self.assertEqual(report["counts"]["merged_candidates"], 3)
        self.assertEqual(len(report["groups"][0]["triggers"]), 4)
        self.assertEqual(report["groups"][0]["triggers"][-1]["condition"], "None")
        self.assertEqual(sum(schema == RECONCILIATION_SCHEMA for _, schema in calls), 1)

    def test_empty_audits_skip_reconciliation(self):
        def empty(prompt, schema):
            self.assertEqual(schema, AUDIT_SCHEMA)
            return {"findings": []}
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, empty, "offline", name="review-changes", args={"changes": DIFF})
        self.assertEqual(result["model_calls"], 3)
        self.assertEqual(result["result"]["groups"], [])
        self.assertEqual(result["result"]["findings"], [])

    def test_same_location_and_title_do_not_force_independent_groups_to_merge(self):
        changes = ("--- a/items.py\n+++ b/items.py\n@@ -1,2 +1,2 @@\n def ratio(values, divisor):\n"
                   "-    return values[0]\n+    return values[1] / divisor\n")
        first = dict(FINDING, title="Incorrect result", reason="Index 1 fails for a one-element list; index 0 previously worked.")
        second = dict(FINDING, title="Incorrect result", reason="The newly introduced division raises for divisor=0.")
        triggers = [trigger(["candidate-001"], "values=[7], divisor=1", "IndexError", "7"),
                    trigger(["candidate-002"], "values=[7,8], divisor=0", "ZeroDivisionError", "7")]
        for item in triggers:
            item["evidence"][0]["quote"] = "return values[1] / divisor"
        resolution = {"groups": [group(["candidate-001"], finding=first, triggers=triggers[:1], root_cause="Wrong element index"),
                                  group(["candidate-002"], finding=second, triggers=triggers[1:], root_cause="Unchecked division introduced")]}
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, self.runner([
                [audited(first, [{"condition": "values=[7], divisor=1", "actual": "IndexError", "expected": "7"}])],
                [audited(second, [{"condition": "values=[7,8], divisor=0", "actual": "ZeroDivisionError", "expected": "7"}])], []], resolution),
                                  "offline", name="review-changes", args={"changes": changes})
        self.assertEqual(len(result["result"]["findings"]), 2)
        self.assertEqual(result["result"]["counts"]["merged_candidates"], 0)
        # Backend partition handling does not prove the mock's semantic assertions.

    def test_unverified_and_rejected_candidates_remain_traceable(self):
        resolution = {"groups": [group(["candidate-001"], status="unverified"), group(["candidate-002"], status="rejected")]}
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, self.runner([[FINDING], [FINDING], []], resolution),
                                  "offline", name="review-changes", args={"changes": DIFF})
        report = result["result"]
        self.assertEqual(report["review_status"], "needs_evidence")
        self.assertEqual(report["findings"], [])
        self.assertEqual(len(report["unverified_findings"]), 1)
        self.assertEqual(report["counts"]["rejected_candidates"], 1)
        self.assertEqual(len(report["candidates"]), 2)

    def test_cross_reference_and_evidence_errors_are_rejected(self):
        candidates = [candidate(1), candidate(2)]
        valid = {"groups": [group(["candidate-001", "candidate-002"])]}
        malformed = []
        def change(edit):
            value = deepcopy(valid)
            edit(value)
            malformed.append(value)
        change(lambda value: value["groups"][0]["candidate_ids"].pop())
        change(lambda value: value["groups"][0]["candidate_ids"].append("invented"))
        change(lambda value: value["groups"].append(deepcopy(value["groups"][0])))
        change(lambda value: value["groups"][0]["candidate_ids"].append("candidate-001"))
        change(lambda value: value["groups"][0]["finding"].update(line=99))
        change(lambda value: value["groups"][0]["triggers"][0]["evidence"][0].update(quote="invented code"))
        change(lambda value: value["groups"][0]["triggers"][0]["evidence"][0].update(path="elsewhere.py"))
        change(lambda value: value["groups"][0]["triggers"][0]["evidence"][0].update(quote="   "))
        change(lambda value: value["groups"][0]["triggers"].clear())
        change(lambda value: value["groups"][0]["triggers"][0]["trigger_ids"].pop())
        change(lambda value: value["groups"][0]["triggers"][0]["trigger_ids"].append("invented"))
        change(lambda value: value["groups"][0].update(status="unverified"))
        change(lambda value: value["groups"][0].update(status="rejected"))
        for index, value in enumerate(malformed):
            with self.subTest(index=index), self.assertRaises(ValueError):
                validate(value, RECONCILIATION_SCHEMA)
                validate_reconciliation(value, candidates, DIFF)
        validate_reconciliation(valid, candidates, DIFF)

    def test_candidate_cannot_borrow_trigger_reference_from_another_group(self):
        value = {"groups": [group(["candidate-001"]), group(["candidate-002"])]}
        value["groups"][0]["triggers"][0]["trigger_ids"] = ["trigger-002-01"]
        with self.assertRaises(ValueError):
            validate_reconciliation(value, [candidate(1), candidate(2)], DIFF)

    def test_invalid_reconciliation_is_corrected_before_persistence(self):
        valid = {"groups": [group(["candidate-001"])]}
        invalid = {"groups": [group(["invented"])]}
        attempts = []
        def runner(prompt, schema):
            if schema == RECONCILIATION_SCHEMA:
                attempts.append(prompt)
                return deepcopy(invalid if len(attempts) == 1 else valid)
            return {"findings": [audited(FINDING)] if "功能错误" in prompt else []}
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, runner, "offline", name="review-changes", args={"changes": DIFF})
            journal = json.loads((Path(workspace) / ".codeagent/workflows" / (result["run_id"] + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_calls"], 5)
        self.assertEqual(len(journal["steps"]), 4)
        self.assertNotIn(invalid, journal["steps"].values())
        self.assertIn("修正上一次响应", attempts[1])

    def test_repeated_invalid_reconciliation_stops_after_one_correction(self):
        runner = self.runner([[FINDING], [], []], {"groups": [group(["invented"])]})
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, runner, "offline", name="review-changes", args={"changes": DIFF})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["model_calls"], 5)
        self.assertNotIn("result", result)

    def test_failed_audit_reuses_two_finished_audits_then_reconciles(self):
        started = Barrier(3, timeout=5)
        def fail_compatibility(prompt, schema):
            self.assertEqual(schema, AUDIT_SCHEMA)
            started.wait()
            if "兼容性" in prompt:
                raise ConnectionError("Simulated model failure")
            return {"findings": [audited(FINDING)] if "功能错误" in prompt else []}
        calls = []
        resolution = {"groups": [group(["candidate-001"])]}
        with TemporaryDirectory() as workspace:
            first = run_workflow(workspace, fail_compatibility, "offline", name="review-changes", args={"changes": DIFF})
            resumed = run_workflow(workspace, self.runner([[], [], []], resolution, calls), "offline",
                                   name="review-changes", resume_from_run_id=first["run_id"])
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["model_calls"], 3)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["cached_steps"], 2)
        self.assertEqual(resumed["model_calls"], 2)

    def test_failed_batch_resumes_without_rerunning_audits_or_legacy_verdict(self):
        resolution = {"groups": [group(["candidate-001"])]}
        def fail_batch(prompt, schema):
            if schema == RECONCILIATION_SCHEMA:
                raise ConnectionError("Simulated batch failure")
            return {"findings": [audited(FINDING)] if "功能错误" in prompt else []}
        def resume_batch(prompt, schema):
            self.assertEqual(schema, RECONCILIATION_SCHEMA)
            return deepcopy(resolution)
        with TemporaryDirectory() as workspace:
            first = run_workflow(workspace, fail_batch, "offline", name="review-changes", args={"changes": DIFF})
            path = Path(workspace) / ".codeagent/workflows" / (first["run_id"] + ".json")
            state = json.loads(path.read_text(encoding="utf-8"))
            state["steps"]["a" * 64] = {"confirmed": True}
            path.write_text(json.dumps(state), encoding="utf-8")
            resumed = run_workflow(workspace, resume_batch, "offline", name="review-changes", resume_from_run_id=first["run_id"])
        self.assertEqual(first["model_calls"], 4)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["cached_steps"], 3)
        self.assertEqual(resumed["model_calls"], 1)

    def test_completed_batch_is_reused_with_stable_candidate_ids(self):
        with TemporaryDirectory() as workspace:
            first = run_workflow(workspace, self.runner([[FINDING], [], []], {"groups": [group(["candidate-001"])]}),
                                 "offline", name="review-changes", args={"changes": DIFF})
            resumed = run_workflow(workspace, Mock(side_effect=AssertionError("Should use cache")), "offline",
                                   name="review-changes", resume_from_run_id=first["run_id"])
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["cached_steps"], 4)
        self.assertEqual(resumed["model_calls"], 0)
        self.assertEqual(resumed["result"], first["result"])

    def test_tampered_cached_cross_reference_is_rejected(self):
        with TemporaryDirectory() as workspace:
            first = run_workflow(workspace, self.runner([[FINDING], [], []], {"groups": [group(["candidate-001"])]}),
                                 "offline", name="review-changes", args={"changes": DIFF})
            path = Path(workspace) / ".codeagent/workflows" / (first["run_id"] + ".json")
            state = json.loads(path.read_text(encoding="utf-8"))
            cached = next(value for value in state["steps"].values() if "groups" in value)
            cached["groups"][0]["candidate_ids"] = ["invented"]
            path.write_text(json.dumps(state), encoding="utf-8")
            resumed = run_workflow(workspace, Mock(side_effect=AssertionError("Cache must be validated")), "offline",
                                   name="review-changes", resume_from_run_id=first["run_id"])
        self.assertEqual(resumed["status"], "failed")
        self.assertEqual(resumed["model_calls"], 0)

    def test_unlocatable_candidate_can_be_rejected_but_not_confirmed(self):
        finding = dict(FINDING, path="../outside.py")
        candidates = [candidate(1, finding)]
        validate_reconciliation({"groups": [group(["candidate-001"], finding=finding, status="rejected")]}, candidates, DIFF)
        with self.assertRaises(ValueError):
            validate_reconciliation({"groups": [group(["candidate-001"], finding=finding)]}, candidates, DIFF)

    def test_headerless_or_deleted_code_cannot_establish_new_side_location(self):
        for changes in ("@@ -1 +1 @@\n-old\n+new", "--- a/items.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-old"):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_reconciliation({"groups": [group(["candidate-001"])]}, [candidate(1)], changes)

    def test_diff_index_respects_hunk_counts_and_header_like_code(self):
        changes = ('--- a/items.py\n+++ b/items.py\n@@ -1,2 +1,2 @@\n-old1\n-old2\n+++ value\n+diff --git text\n'
                   '--- a/other.py\n+++ b/other.py\n@@ -0,0 +5,1 @@\n+new\n')
        self.assertEqual(diff_lines(changes), {("items.py", 1): "++ value", ("items.py", 2): "diff --git text", ("other.py", 5): "new"})
        for header, expected in [('"b/file with spaces.py"', "file with spaces.py"),
                                 ('"b/\\344\\270\\255.py"', "中.py")]:
            with self.subTest(header=header):
                self.assertEqual(diff_lines("+++ " + header + "\n@@ -0,0 +1 @@\n+value\n"), {(expected, 1): "value"})
        self.assertEqual(diff_lines('+++ "b/one", b"two"\n@@ -0,0 +1 @@\n+value\n'), {})

    def test_model_step_reserves_bounded_larger_output_for_batch(self):
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content='{"groups":[]}'))], usage=None)
        model_step(client, "offline", "fixture", RECONCILIATION_SCHEMA)
        self.assertEqual(client.chat.completions.create.call_args.kwargs["max_tokens"], BATCH_OUTPUT_TOKENS)
        model_step(client, "offline", "fixture", FINDINGS_SCHEMA)
        self.assertEqual(client.chat.completions.create.call_args.kwargs["max_tokens"], 1400)
        model_step(client, "offline", "fixture", AUDIT_SCHEMA)
        self.assertEqual(client.chat.completions.create.call_args.kwargs["max_tokens"], AUDIT_OUTPUT_TOKENS)
