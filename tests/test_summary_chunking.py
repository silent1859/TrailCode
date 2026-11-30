from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from context_eval import history_fixture, summary_reply
from s01_agent_loop import ContextCapacityError
from s08_context_compact import ContextManager, SUMMARY_FIELDS, dump, validate_summary


def source_rows(prompt):
    original = prompt.split("\n上次摘要无效：", 1)[0]
    return [json.loads(line) for line in original.split("\nrecords:\n", 1)[1].splitlines()]


def evidence_summary(prompt):
    rows = source_rows(prompt)
    result = {field: [] for field in SUMMARY_FIELDS}
    result["key_findings"] = [{"text": "Recorded evidence remains available.", "source_refs": [rows[0]["ref_id"]]}]
    return json.dumps(result)


class SummaryChunkingTest(unittest.TestCase):
    def test_fitting_message_includes_tail_and_all_forty_samples(self):
        body = "\n".join(f"sample={index:03} detail=" + "x" * 100 for index in range(40)) + "\nTAIL_REQUIREMENT"
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "original request"},
                   {"role": "assistant", "content": body}, {"role": "user", "content": "continue"}]
        original = deepcopy(history)
        context = ContextManager(context_window=16384)
        context.index(history)
        batch = context.summary_batch(history, 0, 3, None)
        rows = source_rows(batch.prompt)
        record = next(row for row in rows if row["seq"] == 3)
        self.assertEqual(json.loads(record["record"])["content"], body)
        self.assertEqual(record["record"].count("sample="), 40)
        self.assertIn("TAIL_REQUIREMENT", record["record"])
        self.assertGreater(len(record["record"]), 1600)
        self.assertFalse(record["fragment"])
        self.assertEqual((record["char_start"], record["char_end"]), (0, record["total_chars"]))
        self.assertEqual((batch.covered, batch.cursor), (3, (3, 0)))
        self.assertTrue(context.summary_prompt_fits(batch.prompt))
        self.assertEqual(history, original)

    def test_multibyte_oversized_message_has_contiguous_complete_budgeted_chunks(self):
        history = [{"role": "system", "content": "system"},
                   {"role": "assistant", "content": "中🌲\\\"\n" * 2500 + "UNIQUE_TAIL"},
                   {"role": "user", "content": "continue"}]
        context = ContextManager(context_window=4096)
        context.index(history)
        cursor, through, previous = (1, 0), 0, None
        parts = []
        while cursor[0] < 2:
            batch = context.summary_batch(history, through, 2, previous, cursor=cursor)
            rows = source_rows(batch.prompt)
            self.assertTrue(context.summary_prompt_fits(batch.prompt))
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["char_start"], sum(len(part) for part in parts))
            self.assertEqual(row["char_end"] - row["char_start"], len(row["record"]))
            self.assertEqual(row["total_chars"], len(dump(history[1])))
            self.assertTrue(row["fragment"])
            parts.append(row["record"])
            previous = validate_summary(evidence_summary(batch.prompt), batch.refs, batch.spans)
            through, cursor = batch.covered, batch.cursor
            if cursor[0] < 2:
                self.assertEqual(through, 0)
            self.assertLess(len(parts), 100)
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), dump(history[1]))
        self.assertEqual(json.loads("".join(parts))["content"], history[1]["content"])
        self.assertEqual(through, 2)

    def test_tool_group_boundary_waits_for_all_results_and_refs_are_visible_only(self):
        history = [{"role": "system", "content": "system"},
            {"role": "assistant", "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "read_file", "arguments": dump({"path": "x" * 12000})}},
                {"id": "b", "type": "function", "function": {"name": "read_file", "arguments": dump({"path": "b.py"})}}]},
            {"role": "tool", "tool_call_id": "a", "content": dump({"path": "a.py", "lines": [{"line": 1, "text": "first"}]})},
            {"role": "tool", "tool_call_id": "b", "content": dump({"path": "b.py", "lines": [{"line": 2, "text": "second"}]})},
            {"role": "user", "content": "continue"}]
        context = ContextManager(context_window=4096)
        context.index(history)
        cursor, through, previous = (1, 0), 0, None
        seen = set()
        while cursor[0] < 4:
            batch = context.summary_batch(history, through, 4, previous, cursor=cursor)
            rows = source_rows(batch.prompt)
            previous_refs = {ref for items in (previous or {}).values() for item in items for ref in item["source_refs"]}
            seen.update(row["ref_id"] for row in rows)
            self.assertEqual(batch.refs, previous_refs | {row["ref_id"] for row in rows})
            for row in rows:
                if row["seq"] == 2 and row["char_end"] < row["total_chars"]:
                    self.assertNotIn(context.ref_ids[2], batch.refs)
                    self.assertNotIn(context.ref_ids[3], batch.refs)
            if batch.cursor[0] < 4:
                self.assertEqual(batch.covered, 0)
            previous = validate_summary(evidence_summary(batch.prompt), batch.refs, batch.spans)
            through, cursor = batch.covered, batch.cursor
        self.assertEqual(through, 4)
        self.assertEqual(seen, set(context.ref_ids[1:4]))
        self.assertIn((context.ref_ids[3], "lines"), batch.spans)

    def test_tool_source_spans_are_not_authorized_by_a_partial_json_record(self):
        history = [{"role": "system", "content": "system"},
                   {"role": "assistant", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                   {"role": "tool", "tool_call_id": "a", "content": dump({"lines": [{"line": 1, "text": "evidence"}]})},
                   {"role": "user", "content": "continue"}]
        context = ContextManager(context_window=16384)
        context.index(history)
        # Make this projected tool record large without changing its valid excerpt.
        project = context.project_result
        def projected(message, index, limit, **kwargs):
            value = project(message, index, limit, **kwargs)
            if index == 2:
                value = {**value, "padding": "x" * 5000}
            return value
        with patch.object(context, "project_result", side_effect=projected), \
             patch.object(context, "summary_prompt_fits", side_effect=lambda prompt: len(prompt) < 3500):
            first = context.summary_batch(history, 0, 3, None)
            batch = context.summary_batch(history, first.covered, 3, None, cursor=first.cursor)
        self.assertTrue(source_rows(batch.prompt)[0]["fragment"])
        self.assertNotIn((context.ref_ids[2], "lines"), batch.spans)

    def test_dangling_tool_group_is_rejected_before_summarization(self):
        history = [{"role": "system", "content": "system"},
                   {"role": "assistant", "tool_calls": [{"id": "missing", "function": {"name": "read_file", "arguments": "{}"}}]},
                   {"role": "user", "content": "continue"}]
        context = ContextManager()
        context.index(history)
        with self.assertRaises(ContextCapacityError):
            context.summary_batch(history, 0, 2, None)

    def test_successful_prepare_finishes_every_selected_old_record_before_commit(self):
        history = history_fixture(100)
        original = deepcopy(history)
        journal = Mock()
        context = ContextManager(context_window=16384, journal=journal)
        rows = []
        def summarize(prompt):
            rows.extend(source_rows(prompt))
            return summary_reply(prompt, SUMMARY_FIELDS)
        context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        recent = [index for index, row in enumerate(history) if row.get("tool_calls")][-2]
        self.assertEqual(context.summary_through_seq, recent)
        self.assertEqual({row["seq"] for row in rows}, set(range(2, recent + 1)))
        journal.store_summary.assert_called_once()
        self.assertEqual(history, original)

    def test_later_chunk_failure_does_not_publish_partial_summary(self):
        history = history_fixture(100)
        original = deepcopy(history)
        journal = Mock()
        context = ContextManager(context_window=16384, journal=journal)
        prompts = []
        def summarize(prompt):
            prompts.append(prompt)
            return evidence_summary(prompt) if len(prompts) == 1 else "invalid"
        with patch.object(context, "summary_prompt_fits", side_effect=lambda prompt: len(prompt) < 4500):
            context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertGreaterEqual(len(prompts), 2)
        self.assertIsNone(context.summary)
        self.assertEqual(context.summary_through_seq, 0)
        journal.store_summary.assert_not_called()
        self.assertEqual(history, original)

    def test_prepare_finishes_oversized_message_before_persisting_summary(self):
        history = [{"role": "system", "content": "system"},
                   {"role": "assistant", "content": "中🌲" * 5000 + "LAST_RECORD_REQUIREMENT"},
                   {"role": "user", "content": "continue"}]
        original = deepcopy(history)
        journal = Mock()
        context = ContextManager(context_window=16384, journal=journal)
        rows = []
        calls = []
        def summarize(prompt):
            calls.append(prompt)
            rows.extend(source_rows(prompt))
            self.assertIsNone(context.summary)
            journal.store_summary.assert_not_called()
            self.assertTrue(context.summary_prompt_fits(prompt))
            return evidence_summary(prompt)
        prepared = context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertGreater(len(calls), 1)
        self.assertEqual("".join(row["record"] for row in rows), dump(history[1]))
        self.assertEqual(context.summary_through_seq, 2)
        self.assertIsNotNone(context.summary)
        self.assertLessEqual(context.cost(prepared, []), context.budget.target)
        journal.store_summary.assert_called_once()
        self.assertEqual(history, original)

    def test_call_cap_mid_record_preserves_history_and_does_not_commit(self):
        history = [{"role": "system", "content": "system"},
                   {"role": "assistant", "content": "中" * 60000},
                   {"role": "user", "content": "continue"}]
        original = deepcopy(history)
        journal = Mock()
        context = ContextManager(context_window=4096, journal=journal)
        summarize = Mock(side_effect=evidence_summary)
        with self.assertRaises(ContextCapacityError):
            context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        self.assertEqual(summarize.call_count, 8)
        self.assertEqual(context.summary_calls, 8)
        self.assertIsNone(context.summary)
        self.assertEqual(context.summary_through_seq, 0)
        journal.store_summary.assert_not_called()
        self.assertEqual(history, original)

    def test_legacy_character_budget_chunks_are_also_complete(self):
        history = [{"role": "system", "content": "system"},
                   {"role": "assistant", "content": "x" * 7000 + "TAIL"},
                   {"role": "user", "content": "continue"}]
        context = ContextManager(6500)
        context.index(history)
        cursor, through, previous = (1, 0), 0, None
        parts = []
        while cursor[0] < 2:
            batch = context.summary_batch(history, through, 2, previous, cursor=cursor)
            self.assertTrue(context.summary_prompt_fits(batch.prompt))
            parts.extend(row["record"] for row in source_rows(batch.prompt))
            previous = validate_summary(evidence_summary(batch.prompt), batch.refs, batch.spans)
            cursor, through = batch.cursor, batch.covered
        self.assertEqual("".join(parts), dump(history[1]))
        self.assertGreater(len(parts), 1)


if __name__ == "__main__":
    unittest.main()
