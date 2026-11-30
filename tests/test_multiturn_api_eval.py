import json
from types import SimpleNamespace
import unittest

from multiturn_api_eval import (EXPECTED, ARMS, append_fixture, context_for, score_configuration,
                                usage_totals, SYSTEM, complete_summary_text, summary_stress_fixture, stress_projection)
from s01_agent_loop import ContextCapacityError
from s08_context_compact import SUMMARY_FIELDS


class MultiturnEvaluationTest(unittest.TestCase):
    def test_token_total_counts_auxiliary_cache_and_unknown_separately(self):
        rows = [{"usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                           "prompt_cache_hit_tokens": 60}},
                {"usage": {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230}},
                {"usage": None}, {"attempted": False}]
        result = usage_totals(rows)
        self.assertEqual(result["total_tokens"], 350)
        self.assertEqual(result["cache_hit_tokens"], 60)
        self.assertEqual(result["missing_usage_requests"], 1)

    def test_numeric_config_is_scored_without_prose_keyword_matching(self):
        self.assertTrue(score_configuration(json.dumps(dict(EXPECTED, risks=["日志中的配置并非目标配置。"])))["passed"])
        self.assertFalse(score_configuration(json.dumps(dict(EXPECTED, retry_delay_ms=250)))["passed"])
        self.assertIsNone(score_configuration("not JSON")["passed"])

    def test_same_tool_records_all_arms_and_explicit_legacy_window_trigger(self):
        seen, commits = {}, {}
        for arm in ARMS:
            context = context_for(arm, context_window=16384)
            history = [{"role": "system", "content": SYSTEM}]
            payloads = []
            for number in range(1, 13):
                append_fixture(history, number, 12, True)
                payloads.append(history[-1]["content"])
                def summarize(prompt):
                    result = {field: [] for field in SUMMARY_FIELDS}
                    records = [json.loads(s) for s in prompt.split("\nrecords:\n", 1)[1].splitlines()]
                    result["goal"] = [{"text": "Continue reviewing order exports.", "source_refs": [records[0]["ref_id"]]}]
                    return json.dumps(result)
                context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
                history.append({"role":"assistant", "content": "Observed checkpoint status is recorded. " * 12})
            seen[arm], commits[arm] = payloads, context.summary_through_seq
        self.assertEqual(seen["raw"], seen["current"])
        self.assertEqual(seen["raw"], seen["trim_only"])
        self.assertGreater(commits["current"], 0)
        self.assertEqual(commits["raw"], 0)
        self.assertEqual(commits["trim_only"], 0)

    def test_large_default_does_not_claim_summary_effect_on_old_fixture(self):
        context = context_for("current")
        history = [{"role":"system", "content":SYSTEM}]
        def unexpected_summary(prompt):
            self.fail("The old 12-turn fixture must not trigger summary at 20x window")
        for number in range(1, 13):
            append_fixture(history, number, 12, True)
            context.prepare(history, [], unexpected_summary, todo=SimpleNamespace(todos=[]))
            history.append({"role":"assistant", "content":"Observed checkpoint status is recorded. " * 12})
        self.assertEqual(context.budget.window, 327680)
        self.assertIsNone(context.summary)

    def test_summary_callback_rejects_length_even_if_json_looks_valid(self):
        reply = lambda reason, text: SimpleNamespace(choices=[SimpleNamespace(finish_reason=reason,
                                                    message=SimpleNamespace(content=text))])
        with self.assertRaises(ContextCapacityError):
            complete_summary_text(reply("length", "{}"))
        with self.assertRaises(ContextCapacityError):
            complete_summary_text(reply("stop", ""))
        self.assertEqual(complete_summary_text(reply("stop", "{}")), "{}")

    def test_large_history_probe_triggers_real_default_and_retains_archive(self):
        context = context_for("current")
        history = summary_stress_fixture()
        before = json.dumps(history)
        cost = stress_projection(context, history, [])
        self.assertGreater(cost, context.budget.trigger)
        self.assertLess(cost, context.budget.input_limit)
        calls = []
        def summarize(prompt):
            calls.append(prompt)
            records = [json.loads(s) for s in prompt.split("\nrecords:\n",1)[1].splitlines()]
            reply = {field:[] for field in SUMMARY_FIELDS}
            reply["goal"] = [{"text":"Review synthetic observations; behavior remains unverified.",
                              "source_refs":[records[0]["ref_id"]]}]
            return json.dumps(reply)
        prepared = context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertEqual(json.dumps(history), before)
        self.assertGreater(context.summary_through_seq, 0)
        self.assertTrue(calls)
        self.assertLessEqual(context.cost(prepared, []), context.budget.target)
