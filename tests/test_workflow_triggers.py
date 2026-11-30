from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from review_workflow import AUDIT_SCHEMA, DIMENSIONS, FINDINGS_SCHEMA, RECONCILIATION_SCHEMA, validate_reconciliation
from workflow_runtime import WorkflowJournal, encode, run_workflow
from review_workflow import validate_review_args
from test_workflow_reconciliation import DIFF, FINDING, audited, candidate, group


CASES = [
    {"condition": "items=[]", "actual": "IndexError", "expected": "None"},
    {"condition": "items is None", "actual": "TypeError", "expected": "None"},
]


def decision(ids, status="confirmed"):
    return {"trigger_ids": ids, "status": status, "explanation": "Explicit fixture decision for every reported condition.",
            "evidence": [{"path": "items.py", "line": 2, "quote": "return items[0]"}] if status == "confirmed" else []}


def multi_candidate():
    item = candidate(1)
    item["triggers"] = [{**case, "trigger_id": f"trigger-001-{index + 1:02}"} for index, case in enumerate(CASES)]
    return item


def resolution(decisions=None):
    return {"groups": [group(["candidate-001"], triggers=decisions if decisions is not None else [
        decision(["trigger-001-01", "trigger-001-02"])])]}


def runner_for(value, calls=None):
    def run(prompt, schema):
        if calls is not None:
            calls.append((prompt, schema))
        if schema == RECONCILIATION_SCHEMA:
            return deepcopy(value)
        return {"findings": [audited(FINDING, CASES)] if "功能错误" in prompt else []}
    return run


class WorkflowTriggerTest(unittest.TestCase):
    def test_two_conditions_in_one_candidate_both_survive_one_root_group(self):
        calls = []
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, runner_for(resolution(), calls), "offline",
                                  name="review-changes", args={"changes": DIFF})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_calls"], 4)
        report = result["result"]
        self.assertEqual(len(report["findings"]), 1)
        self.assertEqual(report["counts"]["reported_triggers"], 2)
        self.assertEqual(report["counts"]["confirmed_triggers"], 2)
        actual = report["groups"][0]["triggers"]
        self.assertEqual([{key: item[key] for key in ("condition", "actual", "expected")} for item in actual], CASES)
        self.assertEqual([item["trigger_id"] for item in actual], ["trigger-001-01", "trigger-001-02"])
        prompt = next(prompt for prompt, schema in calls if schema == RECONCILIATION_SCHEMA)
        self.assertIn("trigger-001-02", prompt)
        self.assertIn("items is None", prompt)

    def test_missing_second_condition_is_rejected_and_not_persisted(self):
        invalid = resolution([decision(["trigger-001-01"])])
        calls = []
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, runner_for(invalid, calls), "offline", name="review-changes", args={"changes": DIFF})
            state = json.loads((Path(workspace) / ".codeagent/workflows" / f"{result['run_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("result", result)
        self.assertEqual(result["model_calls"], 5)
        self.assertEqual(len(state["steps"]), 3)
        prompts = [prompt for prompt, schema in calls if schema == RECONCILIATION_SCHEMA]
        self.assertEqual(len(prompts), 2)
        self.assertIn("Missing trigger decisions: trigger-001-02", prompts[1])

    def test_one_missing_condition_can_be_corrected_without_rerunning_audits(self):
        attempts = []
        normal = runner_for(resolution())
        def run(prompt, schema):
            if schema == RECONCILIATION_SCHEMA:
                attempts.append(prompt)
                return resolution([decision(["trigger-001-01"])]) if len(attempts) == 1 else resolution()
            return normal(prompt, schema)
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, run, "offline", name="review-changes", args={"changes": DIFF})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_calls"], 5)
        self.assertEqual(result["result"]["counts"]["confirmed_triggers"], 2)

    def test_confirmed_root_with_unverified_condition_remains_needs_evidence(self):
        value = resolution([decision(["trigger-001-01"]), decision(["trigger-001-02"], "unverified")])
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, runner_for(value), "offline", name="review-changes", args={"changes": DIFF})
        report = result["result"]
        self.assertEqual(report["review_status"], "needs_evidence")
        self.assertEqual(len(report["findings"]), 1)
        self.assertEqual(report["unverified_findings"], [])
        self.assertEqual(report["unverified_triggers"][0]["condition"], "items is None")
        self.assertEqual(report["counts"]["confirmed_triggers"], 1)
        self.assertEqual(report["counts"]["unverified_triggers"], 1)

    def test_explicit_rejection_retains_the_original_condition_and_explanation(self):
        value = resolution([decision(["trigger-001-01"]), decision(["trigger-001-02"], "rejected")])
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, runner_for(value), "offline", name="review-changes", args={"changes": DIFF})
        report = result["result"]
        self.assertEqual(report["review_status"], "completed")
        item = report["groups"][0]["triggers"][1]
        self.assertEqual(item["status"], "rejected")
        self.assertEqual(item["condition"], CASES[1]["condition"])
        self.assertTrue(item["explanation"])
        self.assertEqual(report["counts"]["rejected_triggers"], 1)

    def test_unknown_duplicate_and_cross_group_condition_ids_are_rejected(self):
        malformed = [
            resolution([decision(["trigger-001-01", "unknown"])]),
            resolution([decision(["trigger-001-01", "trigger-001-01", "trigger-001-02"])]),
            resolution([decision(["trigger-001-01", "trigger-001-02"]), decision(["trigger-001-02"])]),
        ]
        for value in malformed:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_reconciliation(value, [multi_candidate()], DIFF)
        cross = {"groups": [group(["candidate-001"], triggers=[decision(["trigger-002-01"])]),
                            group(["candidate-002"], triggers=[decision(["trigger-001-01", "trigger-001-02"])])]}
        with self.assertRaises(ValueError):
            validate_reconciliation(cross, [multi_candidate(), candidate(2)], DIFF)

    def test_confirmed_condition_requires_real_diff_evidence(self):
        value = resolution()
        value["groups"][0]["triggers"][0]["evidence"] = []
        with self.assertRaises(ValueError):
            validate_reconciliation(value, [multi_candidate()], DIFF)
        value = resolution()
        value["groups"][0]["triggers"][0]["evidence"][0]["quote"] = "invented statement"
        with self.assertRaises(ValueError):
            validate_reconciliation(value, [multi_candidate()], DIFF)

    def test_group_status_cannot_hide_unverified_or_rejected_conditions(self):
        value = resolution([decision(["trigger-001-01", "trigger-001-02"], "unverified")])
        with self.assertRaises(ValueError):
            validate_reconciliation(value, [multi_candidate()], DIFF)
        value["groups"][0]["status"] = "unverified"
        validate_reconciliation(value, [multi_candidate()], DIFF)
        value["groups"][0]["triggers"][0]["status"] = "rejected"
        with self.assertRaises(ValueError):
            validate_reconciliation(value, [multi_candidate()], DIFF)

    def test_audit_must_explicitly_list_conditions_instead_of_reason_only(self):
        def run(prompt, schema):
            self.assertEqual(schema, AUDIT_SCHEMA)
            return {"findings": [dict(FINDING, reason="Both empty list and None regress.")] if "功能错误" in prompt else []}
        with TemporaryDirectory() as workspace:
            result = run_workflow(workspace, run, "offline", name="review-changes", args={"changes": DIFF})
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("result", result)

    def test_cached_result_missing_a_condition_is_rejected_without_model_calls(self):
        with TemporaryDirectory() as workspace:
            first = run_workflow(workspace, runner_for(resolution()), "offline", name="review-changes", args={"changes": DIFF})
            path = Path(workspace) / ".codeagent/workflows" / f"{first['run_id']}.json"
            saved = json.loads(path.read_text(encoding="utf-8"))
            verdict = next(value for value in saved["steps"].values() if "groups" in value)
            verdict["groups"][0]["triggers"][0]["trigger_ids"].remove("trigger-001-02")
            path.write_text(json.dumps(saved), encoding="utf-8")
            def unexpected(prompt, schema):
                raise AssertionError("Invalid cache must fail validation before calling a model")
            resumed = run_workflow(workspace, unexpected, "offline", name="review-changes", resume_from_run_id=first["run_id"])
        self.assertEqual(resumed["status"], "failed")
        self.assertEqual(resumed["model_calls"], 0)

    def test_legacy_audits_without_conditions_are_not_silently_reused(self):
        with TemporaryDirectory() as workspace:
            directory = Path(workspace) / ".codeagent/workflows"
            directory.mkdir(parents=True)
            run_id = f"workflow_{uuid4().hex}"
            journal = WorkflowJournal(directory / f"{run_id}.json", "review-changes", {"changes": DIFF}, validate_review_args, resume=False)
            for index, (name, focus) in enumerate(DIMENSIONS):
                prompt = (f"审查以下代码改动中的{focus}。引用可核实的文件和行号。"
                          f"依据不足时返回空的 findings。\n代码改动：{json.dumps(DIFF, ensure_ascii=False)}")
                key = sha256(encode(["offline", f"audit:{name}", prompt, FINDINGS_SCHEMA]).encode("utf-8")).hexdigest()
                journal.record(key, {"findings": [FINDING] if index == 0 else []})
            journal.set_status("failed", error="Old reconciliation not available")
            resumed = run_workflow(workspace, runner_for(resolution()), "offline", name="review-changes", resume_from_run_id=run_id)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["cached_steps"], 0)
        self.assertEqual(resumed["model_calls"], 4)
        self.assertEqual(resumed["result"]["counts"]["reported_triggers"], 2)


if __name__ == "__main__":
    unittest.main()
