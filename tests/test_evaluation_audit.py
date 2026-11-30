from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from benchmark_runtime import evaluate as score_review
from context_eval import CONSTRAINT, evaluate as score_context, summary_reply
from evaluation_checks import context_assessment, decode_json_object, decode_selection, memory_assessment, tool_flow_assessment
from live_api_eval import Campaign, check_generated_function
from memory_store import Memory
from retrieval_eval import evaluate as score_retrieval
from s08_context_compact import SUMMARY_FIELDS


class EvaluationAuditTest(unittest.TestCase):
    def test_translated_constraint_is_not_automatically_failed(self):
        def translated(prompt, maximum):
            value = json.loads(summary_reply(prompt, SUMMARY_FIELDS))
            for item in value["constraints"]:
                item["text"] = "保持 login(user, timeout=30) 不变。"
            return json.dumps(value, ensure_ascii=False)
        row = score_context(summarizer=translated, context_window=16384)["records"][0]
        self.assertFalse(row["exact_constraint_text_present"])
        self.assertTrue(row["mechanism_passed"])
        self.assertIsNone(row["constraint_preserved"])
        self.assertIsNone(row["passed"])
        self.assertTrue(row["requires_semantic_review"])

    def test_literal_match_does_not_establish_semantic_truth(self):
        # A summary can quote the old sentence while saying it no longer applies.
        text = "This requirement has been revoked: " + CONSTRAINT
        result = context_assessment(CONSTRAINT in text, True, fixture_control=False)
        self.assertTrue(result["exact_constraint_text_present"])
        self.assertIsNone(result["passed"])

    def test_right_line_wrong_reason_is_not_quality_success(self):
        finding = {"path":"items.py","line":2,"title":"SQL injection","reason":"unrelated invented explanation"}
        score = score_review([finding], [{"path":"items.py","line":2}])
        self.assertTrue(score["position_match"])
        self.assertIsNone(score["success"])

    def test_nearby_anchor_is_only_a_location_mismatch(self):
        score = score_review([{"path":"./items.py","line":1}], [{"path":"items.py","line":2}])
        self.assertFalse(score["position_match"])
        self.assertIsNone(score["success"])

    def test_same_line_reports_are_not_silently_counted_as_independent_or_duplicates(self):
        score = score_review([{"path":"items.py","line":2,"title":title} for title in ["empty input","None input","empty list"]],
                             [{"path":"items.py","line":2}])
        self.assertEqual(score["reported_findings"], 3)
        self.assertEqual(score["same_position_extra_reports"], 2)
        self.assertIsNone(score["semantic_duplicate_count"])
        self.assertIsNone(score["success"])

    def test_negated_memory_keywords_do_not_pass_semantics(self):
        for expectation, text in [("english", "以后不要使用英文。"), ("chinese", "不要用中文。"),
                                  ("postgresql", "项目不使用 PostgreSQL。")]:
            with self.subTest(expectation=expectation):
                after = {"preference":Memory("preference","user","preference",text)}
                result = memory_assessment({}, after, expectation)
                self.assertTrue(result["heuristic_signal_matched"])
                self.assertIsNone(result["passed"])

    def test_valid_paraphrase_is_not_failed_by_missing_english_keyword(self):
        after = {"language":Memory("language","user","language","以后以英语作答。")}
        result = memory_assessment({}, after, "english", "language")
        self.assertFalse(result["heuristic_signal_matched"])
        self.assertIsNone(result["passed"])

    def test_persistence_invariants_remain_exact(self):
        before = {"language":Memory("language","user","language","中文")}
        self.assertTrue(memory_assessment(before, before.copy(), "unchanged")["persistence_invariant_passed"])
        self.assertFalse(memory_assessment(before, {}, "unchanged")["persistence_invariant_passed"])

    def test_known_persistence_or_missing_output_failure_still_fails_mechanism(self):
        self.assertFalse(memory_assessment({}, {}, "english", "language")["passed"])
        self.assertFalse(memory_assessment({}, {}, "empty", output_received=False)["passed"])

    def test_answer_keywords_cannot_replace_actual_tool_execution(self):
        result = tool_flow_assessment([], "alpha beta", True)
        self.assertFalse(result["passed"])

    def test_verified_tool_does_not_automatically_validate_negated_answer(self):
        payload = {"path":"fixtures/sample.txt", "lines":[{"text":"alpha"},{"text":"beta"}]}
        result = tool_flow_assessment([{"role":"tool","content":json.dumps(payload)}], "文件里没有 alpha 或 beta。", True)
        self.assertTrue(result["passed"])
        self.assertEqual(result["assessment_scope"], "actual_read_and_stream_protocol")
        self.assertEqual(result["answer_semantic_assessment"], "requires_review")

    def test_infrastructure_exception_is_not_a_semantic_failure(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "preflight.json").write_text(json.dumps({"passed":True,"campaign_limit":2,"actual_api_requests":1}), encoding="utf-8")
            campaign = Campaign(root, 2, {"model":"offline","base_url":"https://example.invalid","api_key":"dummy"})
            def unavailable(control):
                raise ConnectionError("offline fixture")
            row = campaign.case("infrastructure-fixture", unavailable)
            self.assertEqual(row["status"], "unscored_error")
            self.assertIsNone(row["passed"])

    def test_selection_and_artifact_fences_match_production_parser(self):
        self.assertEqual(decode_selection("```json\n[0, 1]\n```", 2), [0,1])
        self.assertEqual(decode_json_object('```json\n{"code":"example"}\n```'), {"code":"example"})
        for text in ("[2]", "[-1]", "[true]", '["0"]'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                decode_selection(text, 2)

    def test_valid_function_outside_verifier_subset_is_unscored(self):
        code = ("def login(user, timeout=30):\n    try:\n        return {'name':user['name'],'timeout':timeout}\n"
                "    except (TypeError, KeyError):\n        return None\n")
        scope = {}
        exec(code, scope)
        self.assertIsNone(scope["login"](None))
        self.assertIsNone(scope["login"]({}))
        self.assertEqual(scope["login"]({"name":"Ann"}), {"name":"Ann","timeout":30})
        result = check_generated_function(code)
        self.assertEqual(result["status"], "unsupported_by_verifier")
        self.assertIsNone(result["passed"])

    def recall_fixture(self, response, suite):
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=response))],usage=None)
        config = {"api_key":"offline-dummy","base_url":"https://example.invalid","model":"offline","deepseek_options":False}
        with patch("eval_config.settings", return_value=config), patch("eval_config.evaluation_client", return_value=nullcontext(client)):
            return score_retrieval(suite, live=True, max_total_calls=10)

    def test_retrieval_uses_actual_catalog_including_dialogue_prefix_effect(self):
        suite = {"cases":[{"id":"catalog-order","count":2,"query":"configuration","relevant":["memory-001"],
                            "entries":[{"index":1,"description":"user preference","body":"configuration preference"}]}]}
        report = self.recall_fixture("```json\n[0]\n```", suite)
        row = next(row for row in report["cases"] if row["strategy"] == "keyword_order")
        self.assertEqual(row["selection_source"], "live_model")
        self.assertEqual(row["selection_recall_at_5"], 1)
        self.assertEqual(row["injected_recall_at_5"], 1)

    def test_fallback_injection_is_not_counted_as_model_selection(self):
        suite = {"cases":[{"id":"fallback","count":1,"query":"login","relevant":["memory-000"],
                            "entries":[{"index":0,"description":"login command","body":"run test"}]}]}
        report = self.recall_fixture("invalid response", suite)
        for row in report["cases"]:
            self.assertEqual(row["injected_recall_at_5"], 1)
            self.assertFalse(row["model_measurement_valid"])
            self.assertIsNone(row["model_selection_recall_at_5"])
