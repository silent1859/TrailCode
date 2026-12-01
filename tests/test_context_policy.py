from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from context_budget import ContextBudget, estimate_request
from context_eval import CONSTRAINT, history_fixture, summary_reply
from execution_runtime import BudgetExceeded, RunControl, model_request, model_request_budget, running
from s01_agent_loop import ContextCapacityError, agent_loop
from s08_context_compact import ContextManager, LEGACY_SUMMARY_FIELDS, SUMMARY_FIELDS, dump, validate_summary
from trailcode import ReplayClient


class ContextPolicyTest(unittest.TestCase):
    def test_defaults_reserve_output_and_safety_then_compute_watermarks(self):
        budget = ContextBudget()
        self.assertEqual((budget.window, budget.output_tokens, budget.safety_tokens), (327680, 4096, 16384))
        self.assertEqual((budget.input_limit, budget.trigger, budget.target, budget.emergency_target), (307200, 245760, 184320, 138240))
        self.assertEqual(ContextBudget(16384).input_limit, 11468)
        self.assertEqual(ContextManager().summary_output_tokens, 30720)
        self.assertEqual(ContextManager(context_window=16384).summary_output_tokens, 1146)
        self.assertEqual(ContextManager(context_window=4096).summary_output_tokens, 512)
        self.assertEqual(ContextBudget(4096, 8000).output_tokens, 1024)
        for window in (True, 4095, -1, "16384"):
            with self.subTest(window=window), self.assertRaises(ValueError):
                ContextBudget(window)

    def test_estimate_counts_utf8_system_and_tool_definitions(self):
        english = [{"role": "system", "content": "abc"}]
        chinese = [{"role": "system", "content": "中文汉"}]
        self.assertGreater(estimate_request(chinese), estimate_request(english))
        self.assertGreater(estimate_request(english, [{"name": "tool", "description": "x" * 200}]), estimate_request(english))
        self.assertEqual(estimate_request([{**english[0], "_internal_source": "ignored"}]), estimate_request(english))

    def test_compresses_before_hard_limit_and_does_not_repeat_without_new_history(self):
        context = ContextManager(context_window=16384)
        history = history_fixture(100)
        original = deepcopy(history)
        context.index(history)
        active = len(history) - 1
        projection = context.project(history, [], active, 14, 0, None, 700, 8000, ())
        self.assertGreater(context.cost(projection, []), context.budget.trigger)
        self.assertLessEqual(context.cost(projection, []), context.budget.input_limit)
        summarize = Mock(side_effect=lambda prompt: summary_reply(prompt, SUMMARY_FIELDS))
        request = context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertLessEqual(context.cost(request, []), context.budget.target)
        self.assertEqual(history, original)
        self.assertIn(CONSTRAINT, dump(request))
        self.assertTrue(context.summary["constraints"])
        count = summarize.call_count
        context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertEqual(summarize.call_count, count)

    def test_emergency_forces_compaction_below_normal_trigger(self):
        # Leave room for the mandatory safety system instruction while keeping
        # this fixture below the normal trigger and above the emergency target.
        context = ContextManager(context_window=18432)
        history = history_fixture()
        summarize = Mock(side_effect=lambda prompt: summary_reply(prompt, SUMMARY_FIELDS))
        normal = context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertLessEqual(context.cost(normal, []), context.budget.trigger)
        summarize.assert_not_called()
        context.emergency()
        compacted = context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertTrue(summarize.called)
        self.assertLessEqual(context.cost(compacted, []), context.budget.emergency_target)
        self.assertFalse(context.emergency_requested)

    def test_invalid_summary_retried_three_times_and_failed_summary_keeps_history(self):
        context = ContextManager(context_window=16384)
        history = history_fixture(100)
        original = deepcopy(history)
        summarize = Mock(return_value="invalid")
        request = context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertEqual(context.summary_calls, 4)
        self.assertEqual(summarize.call_count, 4)
        self.assertEqual(summarize.call_args.args[0].count("上次摘要无效："), 3)
        self.assertIsNone(context.summary)
        self.assertEqual(context.summary_through_seq, 0)
        self.assertEqual(history, original)
        self.assertLessEqual(context.cost(request, []), context.budget.input_limit)
        context.emergency()
        with self.assertRaises(ContextCapacityError):
            context.prepare(history, [], lambda _: "invalid", todo=SimpleNamespace(todos=[]))
        self.assertEqual(context.summary_calls, 4)
        self.assertEqual(history, original)

    def test_summary_can_succeed_on_third_retry_with_specific_feedback(self):
        context = ContextManager(context_window=16384)
        history = history_fixture(100)
        original = deepcopy(history)
        prompts = []
        def summarize(prompt):
            prompts.append(prompt)
            if len(prompts) <= 3:
                raw = {field: [] for field in SUMMARY_FIELDS}
                raw["constraints"] = [{"text": "fact", "source_refs": ["unknown-ref"]}]
                return json.dumps(raw)
            return summary_reply(prompt.split("\n上次摘要无效：", 1)[0], SUMMARY_FIELDS)
        context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertIsNotNone(context.summary)
        self.assertGreater(context.summary_through_seq, 0)
        self.assertGreaterEqual(len(prompts), 4)
        for prompt in prompts[1:4]:
            self.assertIn("constraints[0].source_refs[0]", prompt)
            self.assertIn('未知来源 "unknown-ref"', prompt)
        self.assertEqual(prompts[3].count("上次摘要无效："), 3)
        self.assertEqual(history, original)

    def test_summary_retry_stops_early_when_correction_prompt_exceeds_budget(self):
        context = ContextManager(context_window=16384)
        summarize = Mock(return_value="invalid")
        # Every batch fits; only the added correction feedback exceeds the budget.
        with patch.object(context, "summary_prompt_fits", side_effect=lambda prompt: "上次摘要无效：" not in prompt):
            context.prepare(history_fixture(100), [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertEqual(summarize.call_count, 1)
        self.assertIsNone(context.summary)

    def test_small_summary_batches_cannot_exceed_eight_logical_calls(self):
        context = ContextManager(context_window=4096)
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "original task " + "y" * 1200}]
        history += [{"role": "assistant", "content": "x" * 1200} for _ in range(30)]
        history += [{"role": "user", "content": "continue"}]
        original_batch = context.summary_batch
        def one_record(messages, through, cutoff, previous, *, cursor=None):
            return original_batch(messages, through, min(cutoff, max(1, through) + 1), previous, cursor=cursor)
        with patch.object(context, "summary_batch", side_effect=one_record), self.assertRaises(ContextCapacityError):
            context.prepare(history, [], lambda prompt: summary_reply(prompt, SUMMARY_FIELDS), todo=SimpleNamespace(todos=[]))
        self.assertEqual(context.summary_calls, 8)
        self.assertIsNone(context.summary)

    def test_actual_model_attempt_cap_includes_transient_retries(self):
        error = RuntimeError("temporary")
        error.status_code = 429
        error.response = SimpleNamespace(headers={"retry-after": "0"})
        client = Mock()
        client.chat.completions.create.side_effect = error
        with running(RunControl()), model_request_budget(1) as quota, self.assertRaises(BudgetExceeded):
            model_request(client, messages=[])
        self.assertEqual(quota["used"], 1)
        client.chat.completions.create.assert_called_once()

    def test_mandatory_current_request_is_never_dropped_to_fit(self):
        context = ContextManager(context_window=4096)
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "中" * 10000}]
        original = deepcopy(history)
        ask = Mock()
        with self.assertRaises(ContextCapacityError):
            context.prepare(history, [], ask, todo=SimpleNamespace(todos=[]))
        self.assertEqual(history, original)
        ask.assert_not_called()

    def test_server_calibration_is_model_scoped_and_tracks_last_eight(self):
        context = ContextManager()
        messages = [{"role": "user", "content": "hi"}]
        base = estimate_request(messages, [])
        context.record_usage(SimpleNamespace(usage={"prompt_tokens": base * 2}), messages, [], "a")
        self.assertEqual(context.cost(messages, []), base * 2)
        context.current_model = "b"
        self.assertEqual(context.cost(messages, []), base)
        for _ in range(8):
            context.record_usage(SimpleNamespace(usage={"prompt_tokens": 1}), messages, [], "a")
        self.assertEqual(context.cost(messages, []), base)
        self.assertEqual(len(context.usage_ratios["a"]), 8)

    def test_primary_output_limit_and_usage_observer_are_wired(self):
        context = ContextManager(context_window=4096)
        client = ReplayClient([{"content": "done"}])
        create = client.create
        requests = []
        def record(**request):
            requests.append(request)
            response = create(**request)
            response.usage = {"prompt_tokens": 800, "completion_tokens": 2}
            return response
        client.create = record
        answer = agent_loop(client, "offline", [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}],
                            Path.cwd(), tools=[], prepare_request=context.request_builder(SimpleNamespace(todos=[])))
        self.assertEqual(answer, "done")
        self.assertEqual(requests[0]["max_tokens"], 1024)
        self.assertEqual(context.last_server_usage["input_tokens"], 800)

    def test_legacy_summary_and_explicit_character_budget_remain_usable(self):
        raw = {field: [] for field in LEGACY_SUMMARY_FIELDS}
        raw["key_findings"] = [{"text": "fact", "source_refs": ["ref"]}]
        result = validate_summary(json.dumps(raw), {"ref"})
        self.assertEqual(result["goal"], [])
        self.assertEqual(result["constraints"], [])
        context = ContextManager(6500)
        context.prepare(history_fixture(), [], lambda prompt: summary_reply(prompt, SUMMARY_FIELDS), todo=SimpleNamespace(todos=[]))
        self.assertLessEqual(context.last_usage["total_chars"], 6500)

    def test_summary_accepts_many_valid_refs_and_deduplicates_in_order(self):
        for count in (10, 64):
            with self.subTest(count=count):
                refs = [f"ref-{index}" for index in range(count)]
                raw = {field: [] for field in SUMMARY_FIELDS}
                raw["key_findings"] = [{"text": "fact", "source_refs": [*refs, refs[0], refs[-1]]}]
                result = validate_summary(json.dumps(raw), set(refs))
                self.assertEqual(result["key_findings"][0]["source_refs"], refs)

    def test_summary_ref_validation_still_rejects_invalid_or_missing_sources(self):
        refs = [f"ref-{index}" for index in range(10)]
        for invalid in ([], "ref-0", [*refs, "unknown"], [*refs, 1], [*refs, {}]):
            with self.subTest(refs=invalid):
                raw = {field: [] for field in SUMMARY_FIELDS}
                raw["key_findings"] = [{"text": "fact", "source_refs": invalid}]
                with self.assertRaises(ContextCapacityError):
                    validate_summary(json.dumps(raw), set(refs))
        raw = {field: [] for field in SUMMARY_FIELDS}
        raw["key_findings"] = [{"text": "fact", "source_refs": refs}]
        raw["next_steps"] = [{"text": "Investigate further", "source_refs": []}]
        result = validate_summary(json.dumps(raw), set(refs))
        self.assertEqual(result["next_steps"][0]["source_refs"], [])

    def test_next_steps_without_refs_are_normalized_in_current_and_legacy_summaries(self):
        for fields in (SUMMARY_FIELDS, LEGACY_SUMMARY_FIELDS):
            with self.subTest(fields=fields):
                raw = {field: [] for field in fields}
                raw["key_findings"] = [{"text": "fact", "source_refs": ["ref"]}]
                raw["next_steps"] = [{"text": "Investigate further"}]
                result = validate_summary(json.dumps(raw), {"ref"})
                self.assertEqual(result["next_steps"], [{"text": "Investigate further", "source_refs": []}])
                # Normalized output is safe to validate and reuse in the next summary batch.
                self.assertEqual(validate_summary(json.dumps(result), {"ref"}), result)
                self.assertEqual(result["key_findings"][0]["source_refs"], ["ref"])

    def test_next_steps_supplied_refs_are_still_validated(self):
        for refs in (None, "ref", ["unknown"], [1], [{}]):
            with self.subTest(refs=refs):
                raw = {field: [] for field in SUMMARY_FIELDS}
                raw["key_findings"] = [{"text": "fact", "source_refs": ["ref"]}]
                raw["next_steps"] = [{"text": "Investigate further", "source_refs": refs}]
                with self.assertRaises(ContextCapacityError):
                    validate_summary(json.dumps(raw), {"ref"})
        raw["next_steps"][0]["source_refs"] = ["ref", "ref"]
        result = validate_summary(json.dumps(raw), {"ref"})
        self.assertEqual(result["next_steps"][0]["source_refs"], ["ref"])

    def test_summary_validation_reports_field_paths_and_actual_failure_reasons(self):
        cases = [
            ({}, ("key_findings[0]", "缺少必要字段", '"text"', '"source_refs"')),
            (None, ("key_findings[0]", "必须是对象")),
            ({"text": "fact", "source_refs": ["ref"], "extra": True}, ("key_findings[0]", "不支持的字段", '"extra"')),
            ({"text": 1, "source_refs": ["ref"]}, ("key_findings[0].text", "必须是字符串")),
            ({"text": "  ", "source_refs": ["ref"]}, ("key_findings[0].text", "非空白")),
            ({"text": "x" * 450, "source_refs": ["ref"]}, ("key_findings[0].text", "450", "400")),
            ({"text": "fact", "source_refs": "ref"}, ("key_findings[0].source_refs", "必须是数组")),
            ({"text": "fact", "source_refs": []}, ("key_findings[0].source_refs", "至少需要一个")),
            ({"text": "fact", "source_refs": ["ref", 1]}, ("key_findings[0].source_refs[1]", "必须是字符串")),
            ({"text": "fact", "source_refs": ["ref", "unknown"]}, ("key_findings[0].source_refs[1]", '未知来源 "unknown"')),
        ]
        for item, expected in cases:
            with self.subTest(item=item):
                raw = {field: [] for field in SUMMARY_FIELDS}
                raw["key_findings"] = [item]
                with self.assertRaises(ContextCapacityError) as caught:
                    validate_summary(json.dumps(raw), {"ref"})
                for fragment in expected:
                    self.assertIn(fragment, str(caught.exception))

    def test_summary_validation_reports_root_and_field_shape_errors(self):
        cases = [([], ("根节点", "JSON 对象")), ({}, ("缺少字段", '"constraints"'))]
        for field_value, expected in (({}, ("key_findings", "必须是数组")),
                                       ([{}] * 9, ("key_findings", "实际 9 项", "8 项"))):
            raw = {field: [] for field in SUMMARY_FIELDS}
            raw["key_findings"] = field_value
            cases.append((raw, expected))
        raw = {field: [] for field in SUMMARY_FIELDS}
        raw["unexpected"] = []
        cases.append((raw, ("不支持的字段", '"unexpected"')))
        for raw, expected in cases:
            with self.subTest(raw=raw), self.assertRaises(ContextCapacityError) as caught:
                validate_summary(json.dumps(raw), {"ref"})
            for fragment in expected:
                self.assertIn(fragment, str(caught.exception))
        with self.assertRaises(ContextCapacityError) as caught:
            validate_summary('{\n "key_findings":\n}', {"ref"})
        self.assertIn("第 3 行第 1 列", str(caught.exception))

    def test_missing_refs_remain_invalid_for_facts_and_suggestions_alone_are_insufficient(self):
        for field in SUMMARY_FIELDS:
            if field == "next_steps":
                continue
            with self.subTest(field=field):
                raw = {name: [] for name in SUMMARY_FIELDS}
                raw["key_findings"] = [{"text": "fact", "source_refs": ["ref"]}]
                raw[field] = [{"text": "unsupported fact"}]
                with self.assertRaises(ContextCapacityError):
                    validate_summary(json.dumps(raw), {"ref"})
        raw = {field: [] for field in SUMMARY_FIELDS}
        raw["next_steps"] = [{"text": "Investigate further"}]
        with self.assertRaises(ContextCapacityError):
            validate_summary(json.dumps(raw), {"ref"})

    def test_summary_correction_retains_all_refs_and_tail_source_spans(self):
        refs = [f"ref-{index}" for index in range(10)]
        span = {"ref_id": refs[-1], "section": "stdout", "start_line": 1, "end_line": 1}
        item = {"item_id": "finding", "text": "old fact", "source_refs": refs, "source_spans": [span]}
        context = ContextManager()
        context.summary = {field: [] for field in SUMMARY_FIELDS}
        context.summary["key_findings"] = [deepcopy(item)]
        args = {"item_id": "finding", "expected_text": "old fact", "action": "correct",
                "new_text": "corrected fact", "evidence_ref": "new-ref", "evidence_quote": "original evidence"}
        self.assertIn("error", context.correct_summary(args))
        self.assertEqual(context.summary["key_findings"][0], item)
        context.visible_evidence["new-ref"] = ("original evidence", "original evidence")
        self.assertEqual(context.correct_summary(args)["status"], "corrected")
        updated = context.summary["key_findings"][0]
        self.assertEqual(updated["source_refs"], ["new-ref", *refs])
        self.assertEqual(updated["source_spans"], [span])
        self.assertEqual(context.correct_summary({**args, "expected_text": "corrected fact"})["status"], "unchanged")

    def test_window_command_changes_session_but_does_not_override_explicit_setting(self):
        context = ContextManager()
        self.assertTrue(context.command("/context window 32768"))
        self.assertEqual(context.budget.window, 32768)
        explicit = ContextManager(context_window=65536)
        explicit.command("/context window 32768")
        self.assertEqual(explicit.budget.window, 65536)


if __name__ == "__main__":
    unittest.main()
