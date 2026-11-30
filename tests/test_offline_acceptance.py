from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from execution_runtime import RunControl, running
from file_checkpoints import FileCheckpoints
from goal_runtime import GoalController
import s01_agent_loop as loop
import s02_tool_use as files
import s03_permission as permission
import s04_hooks as hooks
from s08_context_compact import ContextManager, SUMMARY_FIELDS
from s09_memory import ProjectMemory
from trailcode import ReplayClient
from workflow_runtime import WORKFLOW_TOOL, dispatch_workflow


def call(name, arguments, ident="call"):
    return SimpleNamespace(id=ident, function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))


def tool_message(request):
    return {"tool_calls": [{"id": request.id, "type": "function", "function": vars(request.function)}]}


class OfflineAcceptanceTest(unittest.TestCase):
    def test_workflow_goal_missing_evidence_real_command_and_acceptance(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            verify = ("& '" + sys.executable.replace("'", "''") + "' -c \"print('verified')\"") if os.name == "nt" else f'"{sys.executable}" -c "print(123)"'
            workflow = call("Workflow", {"name": "review-changes", "args": {"changes": "@@ -1 +1 @@\n-old_name\n+new_name"}}, "review")
            command = call("run_command", {"command": verify}, "verify")
            client = ReplayClient([tool_message(workflow), *[{"match": "审查以下", "content": '{"findings":[]}'} for _ in range(3)],
                                   {"content": "Review complete"},
                                   {"content": '{"ok":false,"reason":"Need actual verification","impossible":false}'},
                                   tool_message(command), {"content": "Verification completed"},
                                   {"content": '{"ok":true,"reason":"The tool exited successfully","impossible":false}'}])
            goal = GoalController()
            goal.command("/goal Review changes and run verification", 1)
            control = RunControl()
            approval = Mock(return_value=True)
            control.confirm = approval
            def check(request, workspace):
                return None if request.function.name == "Workflow" else permission.check_permission(request, workspace)
            registry = hooks.create_hooks(permission_hook=check)
            def dispatch(request, workspace):
                return dispatch_workflow(client, "offline", request, workspace) if request.function.name == "Workflow" else files.execute_tool(request, workspace)
            history = [{"role": "system", "content": "Use actual evidence."}, {"role": "user", "content": "Review and verify"}]
            with running(control):
                answer = loop.agent_loop(client, "offline", history, root, tools=[*files.TOOLS, WORKFLOW_TOOL],
                                         tool_executor=lambda request, workspace: hooks.execute_tool(registry, request, workspace, dispatch=dispatch),
                                         goal=goal, max_model_calls=20)
            self.assertEqual(goal.state.status, "achieved")
            self.assertEqual(goal.state.checks, 2)
            self.assertIn("已达成", answer)
            approval.assert_called_once()
            outcomes = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
            self.assertEqual(outcomes[0]["status"], "completed")
            self.assertEqual(outcomes[1]["exit_code"], 0)
            self.assertEqual(client.responses, [])

    def recovery_context(self):
        context = ContextManager()
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "Retain the original output encoding."},
                   {"role": "assistant", "content": "investigating"}, {"role": "user", "content": "Continue"}]
        context.index(history)
        context.summary = {field: [] for field in SUMMARY_FIELDS}
        context.summary_through_seq = 2
        return context, history, context.ref_ids[1]

    def test_search_read_and_append_missing_summary_without_pre_pin(self):
        context, history, ref = self.recovery_context()
        search = call("search_context_history", {"query": "output encoding"}, "search")
        result = context.dispatch(search, Path.cwd())
        self.assertEqual(result["matches"][0]["ref_id"], ref)
        args = {"through_seq": 2, "field": "constraints", "text": "Retain the original output encoding.",
                "evidence_ref": ref, "evidence_quote": "Retain the original output encoding."}
        self.assertIn("error", context.append_summary(args))
        history += [{"role": "assistant", **tool_message(search)}, {"role": "tool", "tool_call_id": "search", "content": json.dumps(result)}]
        context.prepare(history, [], Mock(), todo=SimpleNamespace(todos=[]))
        self.assertEqual(context.append_summary(args)["status"], "appended")
        self.assertEqual(context.append_summary(args)["status"], "unchanged")
        self.assertEqual(context.summary["constraints"][0]["source_refs"], [ref])
        self.assertEqual(context.pins, [])
        prepared = context.prepare(history, [], Mock(), todo=SimpleNamespace(todos=[]))
        self.assertIn("Retain the original output encoding.", json.dumps(prepared))
        self.assertIn("error", context.append_summary({**args, "through_seq": 1}))
        self.assertIn("error", context.append_summary({**args, "text": "fabricated", "evidence_quote": "not in the original"}))
        newer_ref = context.ref_ids[-1]
        context.visible_evidence[newer_ref] = ("newer request", "newer request")
        self.assertIn("error", context.append_summary({**args, "evidence_ref": newer_ref, "text": "newer request", "evidence_quote": "newer request"}))

    def test_history_search_is_bounded_and_does_not_expose_credentials(self):
        context = ContextManager()
        history = [{"role": "system", "content": "system"}] + [{"role": "user", "content": f"target entry {index}"} for index in range(8)]
        history += [{"role": "user", "content": "API_KEY=placeholder-long-credential"}]
        context.index(history)
        page = context.search_history("target", limit=2)
        self.assertEqual(len(page["matches"]), 2)
        self.assertIsNotNone(page["next_offset"])
        next_page = context.search_history("target", before_seq=page["before_seq"], offset=page["next_offset"], limit=2)
        self.assertNotEqual(page["matches"][0]["ref_id"], next_page["matches"][0]["ref_id"])
        self.assertEqual(context.search_history("credential")["matches"], [])
        self.assertIn("error", context.read_source(context.ref_ids[-1]))

    def test_file_success_is_not_reported_after_post_write_content_changes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            control = RunControl()
            checkpoint = FileCheckpoints(root, "session", "turn")
            control.checkpoints = checkpoint
            original = checkpoint.after
            def modified(relative):
                (root / relative).write_bytes(b"external change")
                original(relative)
            with running(control), patch.object(checkpoint, "after", side_effect=modified):
                result = files.write_file(root, path="a.py", content="approved contents")
            self.assertEqual(result["status"], "unknown")
            self.assertEqual((root / "a.py").read_bytes(), b"external change")

    def test_undo_rechecks_after_approval_and_retains_concurrent_manual_change(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            control = RunControl()
            control.checkpoints = FileCheckpoints(root, "session", "turn")
            (root / "a.py").write_bytes(b"old")
            with running(control):
                files.edit_file(root, path="a.py", old_text="old", new_text="new")
            def approve(paths):
                (root / "a.py").write_bytes(b"manual")
                return True
            result = control.checkpoints.undo(approve)
            self.assertEqual(result["status"], "conflict")
            self.assertEqual((root / "a.py").read_bytes(), b"manual")

    def test_explicit_durable_preference_correction_uses_existing_name(self):
        with TemporaryDirectory() as directory:
            memory = ProjectMemory(directory)
            for body in ("Use English", "Use Chinese"):
                answer = json.dumps([{"name": "language", "type": "user", "description": "language preference", "body": body, "scope": "durable"}])
                memory.complete([{"role": "user", "content": "Update my preference for future tasks"}], Mock(return_value=answer))
            self.assertEqual(list(memory.store.list()), ["language"])
            self.assertEqual(memory.store.list()["language"].body, "Use Chinese")


if __name__ == "__main__":
    unittest.main()
