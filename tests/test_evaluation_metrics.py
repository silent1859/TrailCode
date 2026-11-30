from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from context_eval import evaluate
from eval_config import RequestQuota, evaluation_client, settings
from execution_runtime import ApprovalCancelled, BudgetExceeded, RunControl, model_request, running
from goal_runtime import GoalController


class EvaluationMetricsTest(unittest.TestCase):
    def test_compaction_positive_negative_and_pinned_cases(self):
        result = evaluate(include_pin_control=True)
        rows = {row["case"]: row for row in result["records"]}
        self.assertTrue(result["negative_control_detected"])
        self.assertTrue(rows["faithful_summary"]["passed"])
        self.assertFalse(rows["omitted_constraint"]["passed"])
        self.assertTrue(rows["pinned_constraint"]["passed"])
        for row in rows.values():
            self.assertLessEqual(row["request_chars"], row["budget_chars"])
            self.assertTrue(row["old_evidence_retrieved"])
            self.assertTrue(row["long_output_pageable"])

    def test_primary_compaction_evaluation_does_not_pre_pin_the_expected_answer(self):
        result = evaluate()
        self.assertEqual([row["case"] for row in result["records"]], ["faithful_summary", "omitted_constraint"])
        self.assertTrue(all(row["evaluation_role"] == "unpinned_primary" for row in result["records"]))

    def test_policy_comparison_probe_requires_explicit_manual_pin_control(self):
        import subprocess
        import sys

        root = Path(__file__).resolve().parent.parent
        for flags, expected in (([], ["faithful", "omitted_constraint"]), (["--include-pin-control"], ["faithful", "omitted_constraint", "pinned"])):
            result = subprocess.run([sys.executable, "-B", str(root / "evals" / "compaction_probe.py"), str(root), *flags],
                                    cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
            rows = json.loads(result.stdout)["records"]
            self.assertEqual([row["case"] for row in rows], expected)
            self.assertTrue(all(row["evaluation_role"] == "unpinned_primary" for row in rows[:2]))
            if flags:
                self.assertEqual(rows[-1]["evaluation_role"], "manual_pin_control")

    def test_goal_and_compaction_have_separate_trace_durations(self):
        control = RunControl()
        goal = GoalController()
        goal.command("/goal verify", 1)
        def delayed(prompt):
            Event().wait(0.04)
            return '{"ok":false,"impossible":false,"reason":"missing evidence"}'
        with running(control):
            goal.evaluate([], delayed)
            evaluate()
        goal_span = next(item for item in control.events if item["kind"] == "goal.evaluate.finished")
        self.assertGreaterEqual(goal_span["duration_ms"], 20)
        self.assertTrue(any(item["kind"] == "context.compact.finished" for item in control.events))
        self.assertTrue(any(item["kind"] == "context.prepare.finished" for item in control.events))

    def test_env_config_does_not_mutate_environment_or_execute_values(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text('DEEPSEEK_API_KEY="offline-placeholder"\nTRAILCODE_EVAL_BASE_URL=https://example.invalid/v1\nDEEPSEEK_MODEL=example\n', encoding="utf-8")
            with patch.dict("os.environ", {}, clear=True):
                config = settings(path)
                self.assertEqual(config["model"], "example")
                self.assertFalse(config["deepseek_options"])
                self.assertNotIn("DEEPSEEK_API_KEY", __import__("os").environ)
            path.write_text('BAD LINE WITH A PRIVATE VALUE', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, '^Invalid env file syntax at line 1$'):
                settings(path)

    def test_shared_quota_stops_api_attempts_and_compatibility_removes_vendor_options(self):
        client = Mock()
        manager = Mock()
        manager.__enter__ = Mock(return_value=client)
        manager.__exit__ = Mock(return_value=False)
        quota = RequestQuota(1)
        config = {"api_key": "offline-placeholder", "base_url": "https://example.invalid/v1", "model": "example", "deepseek_options": False}
        with patch("openai.OpenAI", return_value=manager), evaluation_client(config, quota) as adapter:
            adapter.chat.completions.create(messages=[], extra_body={"thinking": {"type": "disabled"}})
            with self.assertRaises(BudgetExceeded):
                adapter.chat.completions.create(messages=[])
        client.chat.completions.create.assert_called_once_with(messages=[])
        self.assertEqual(quota.used, 1)

    def test_transient_429_only_retries_once_within_budget(self):
        error = RuntimeError("temporary")
        error.status_code = 429
        error.response = SimpleNamespace(headers={"retry-after": "0"})
        client = Mock()
        client.chat.completions.create.side_effect = [error, SimpleNamespace(usage={"prompt_tokens": 3, "completion_tokens": 1})]
        control = RunControl(max_model_calls=2)
        with running(control):
            model_request(client, messages=[])
        self.assertEqual(control.model_calls, 2)
        self.assertEqual(client.chat.completions.create.call_count, 2)
        self.assertEqual(sum(row["kind"] == "model.retry" for row in control.events), 1)

    def test_cancelled_batch_retains_finished_result_and_marks_unstarted_calls(self):
        from s01_agent_loop import agent_loop
        from trailcode import ReplayClient

        calls = [{"id": str(index), "type": "function", "function": {
            "name": "run_command", "arguments": '{"command":"check"}'}} for index in range(3)]
        client = ReplayClient([{"tool_calls": calls}])
        history = [{"role": "user", "content": "check"}]
        execute = Mock(side_effect=[{"exit_code": 0}, ApprovalCancelled()])
        with self.assertRaises(ApprovalCancelled):
            agent_loop(client, "offline", history, Path.cwd(), tool_executor=execute)
        results = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
        self.assertEqual(results[0]["exit_code"], 0)
        self.assertEqual([row["status"] for row in results[1:]], ["not_executed", "not_executed"])
        self.assertEqual(execute.call_count, 2)


if __name__ == "__main__":
    unittest.main()
