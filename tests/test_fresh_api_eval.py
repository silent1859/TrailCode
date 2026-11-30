from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from execution_runtime import BudgetExceeded
from fresh_api_eval import (FreshCampaign, ROOT, ARMS, SYSTEM, append_round, fixture_behavior, giant_history,
                            load_suite, long_archive_history, fit_stress, new_context, score_fields, write_plan)
from s08_context_compact import dump


class FreshSuiteTest(unittest.TestCase):
    def test_gold_values_are_type_checked_and_prose_is_not_scored_as_semantics(self):
        _, gold = load_suite()
        self.assertTrue(score_fields(json.dumps({**gold["multiturn"], "risks": []}), gold["multiturn"])["passed"])
        invalid = {**gold["multiturn"], "checksum_required": 1}
        self.assertFalse(score_fields(json.dumps(invalid), gold["multiturn"])["passed"])
        self.assertIsNone(score_fields("not JSON", gold["multiturn"])["passed"])

    def test_all_controlled_arms_receive_identical_new_user_tool_records(self):
        spec, _ = load_suite()
        fixtures = []
        for arm in ARMS:
            history = [{"role": "system", "content": SYSTEM}]
            context = new_context(arm)
            for number in range(1, 13):
                append_round(history, spec["multiturn"], number, 12, True)
                context.prepare(history, [], Mock(side_effect=AssertionError("No summary expected here")),
                                todo=SimpleNamespace(todos=[]))
                history.append({"role": "assistant", "content": "Synthetic observation noted."})
            fixtures.append([row for row in history if row["role"] != "assistant" or row.get("tool_calls")])
        self.assertEqual(fixtures[0], fixtures[1])
        self.assertEqual(fixtures[1], fixtures[2])

    def test_stress_has_one_initial_contract_and_does_not_undo_middle_correction(self):
        spec, _ = load_suite()
        history = long_archive_history(spec["multiturn"], 52)
        user = [row["content"] for row in history if row["role"] == "user"]
        self.assertEqual(user, [spec["multiturn"]["initial"], spec["multiturn"]["correction"], spec["multiturn"]["final"]])
        blocks = [row["content"] for row in history if row["role"] == "assistant" and isinstance(row.get("content"), str)]
        self.assertEqual(len(blocks), 52)
        for index, text in enumerate(blocks, 1):
            self.assertEqual(sum(" event=" in line for line in text.splitlines()), 25 + index % 5)

    def test_stress_triggers_default_summary_but_allows_capacity_fallback(self):
        spec, _ = load_suite()
        history, metadata = fit_stress(spec["multiturn"])
        self.assertGreater(metadata["estimated_input"], metadata["trigger"])
        self.assertLess(metadata["estimated_input"], metadata["input_limit"])
        self.assertEqual(metadata["window"], 327680)
        self.assertGreater(len(history), 50)

    def test_giant_message_exceeds_auxiliary_budget_and_tail_is_not_in_final_query(self):
        history = giant_history()
        context = new_context("current", context_window=24576)
        context.index(history)
        batch = context.summary_batch(history, 0, 3, None)
        self.assertEqual(batch.covered, 0)
        self.assertEqual(batch.cursor[0], 1)
        self.assertGreater(batch.cursor[1], 1600)
        self.assertTrue(context.summary_prompt_fits(batch.prompt))
        self.assertNotIn("cedar-27", history[-1]["content"])
        self.assertNotIn("workers改为6", history[-1]["content"])

    def test_workflow_gold_has_behavioral_witnesses_and_clean_case_is_unambiguous(self):
        spec, _ = load_suite()
        all_rows = {case["id"]: fixture_behavior(case) for case in spec["workflow"]}
        allocation = all_rows["allocation-boundaries"]
        self.assertEqual(allocation[0]["before"], {"returned": False})
        self.assertEqual(allocation[0]["after"], {"returned": True})
        self.assertEqual(allocation[1]["before"], {"returned": False})
        self.assertEqual(allocation[1]["after"], {"returned": True})
        self.assertEqual(allocation[2]["before"], allocation[2]["after"])
        independent = all_rows["defaults-and-labels"]
        self.assertEqual(independent[0]["after"], {"exception": "KeyError"})
        self.assertNotEqual(independent[-1]["before"], independent[-1]["after"])
        for row in all_rows["plain-dict-clean-refactor"]:
            self.assertEqual(row["before"], row["after"])

    def test_retrieval_gold_only_names_fixture_records_and_respects_top_five_limit(self):
        spec, gold = load_suite()
        for case in spec["retrieval"]:
            names = {f"fresh-{entry['index']:03}" for entry in case["entries"]}
            self.assertLessEqual(set(gold["retrieval"][case["id"]]), names)
        self.assertEqual(gold["retrieval"]["unrelated-roasting"], [])
        self.assertEqual(len(gold["retrieval"]["six-relevant-top-five"]), 6)
        self.assertNotIn("fresh-083", gold["retrieval"]["preserve-exif-not-lossy"])

    def test_plan_only_contains_no_standard_answers_in_generic_system(self):
        spec, gold = load_suite()
        with TemporaryDirectory() as directory:
            output = Path(directory)
            plan = write_plan(output, spec, gold)
            self.assertEqual(json.loads((output / "private-gold.json").read_text(encoding="utf-8")), gold)
            self.assertIn("Separate scorer-only", plan["gold_policy"])
        for value in ("simulate", "retain_days", "cedar-27", "8081", "fresh-089"):
            self.assertNotIn(value, SYSTEM)

    def test_api_soft_stop_prevents_another_actual_request(self):
        with TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "preflight.json").write_text(json.dumps({"passed": True, "campaign_limit": 100,
                "actual_api_requests": 1, "usage": {"total_tokens": 800000}}), encoding="utf-8")
            campaign = FreshCampaign(output, 100, {"api_key": "offline-placeholder", "model": "offline", "base_url": "https://example.invalid"})
            client = Mock()
            with self.assertRaises(BudgetExceeded):
                campaign.adapter(client).chat.completions.create(messages=[])
            client.chat.completions.create.assert_not_called()
            self.assertEqual(campaign.quota.used, 0)


if __name__ == "__main__":
    unittest.main()
