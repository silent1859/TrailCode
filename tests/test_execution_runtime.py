import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from execution_runtime import BudgetExceeded, ModelResponseError, RunControl, model_request, running
from file_checkpoints import FileCheckpoints, digest
from goal_runtime import GoalController
import s02_tool_use as files
import s03_permission as permissions
from s08_context_compact import ContextManager, is_user_request


class ExecutionRuntimeTest(unittest.TestCase):
    def test_paused_goal_requires_explicit_resume(self):
        goal = GoalController()
        goal.command("/goal tests pass", 1)
        goal.pause("approval refused")
        self.assertFalse(goal.active)
        self.assertEqual(goal.command("why?", 2), "why?")
        self.assertFalse(goal.active)
        goal.command("/goal resume", 2)
        self.assertTrue(goal.active)
        self.assertEqual(goal.state.history_start, 1)

    def test_schema_error_is_rejected_before_approval(self):
        call = SimpleNamespace(function=SimpleNamespace(name="edit_file", arguments=json.dumps({
            "path": "a.py", "old_text": "old", "new_text": []})))
        confirm = Mock()
        result = permissions.check_permission(call, Path.cwd(), confirm=confirm)
        self.assertEqual(result["status"], "invalid_arguments")
        self.assertIn("new_text", result["field"])
        confirm.assert_not_called()

    def test_multi_file_undo_conflict_prevents_any_write(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.py").write_bytes(b"old")
            control = RunControl()
            control.checkpoints = FileCheckpoints(root, "session", "turn")
            with running(control):
                self.assertTrue(files.edit_file(root, path="a.py", old_text="old", new_text="middle")["changed"])
                files.edit_file(root, path="a.py", old_text="middle", new_text="new")
                files.write_file(root, path="b.py", content="created")
            (root / "b.py").write_text("manual", encoding="utf-8")
            saved = FileCheckpoints.latest(root, "session")
            self.assertEqual(saved.undo(lambda _: True)["status"], "conflict")
            self.assertEqual((root / "a.py").read_bytes(), b"new")
            (root / "b.py").write_text("created", encoding="utf-8")
            self.assertEqual(saved.undo(lambda _: True)["status"], "undone")
            self.assertEqual((root / "a.py").read_bytes(), b"old")
            self.assertFalse((root / "b.py").exists())

    def test_incomplete_stream_does_not_dispatch_tool(self):
        chunk = SimpleNamespace(choices=[SimpleNamespace(finish_reason=None, delta=SimpleNamespace(
            content=None, tool_calls=[SimpleNamespace(index=0, id="call", function=SimpleNamespace(name="edit_file", arguments='{"path":'))]))])
        stream = Mock()
        stream.__iter__ = Mock(return_value=iter([chunk]))
        client = Mock()
        client.chat.completions.create.return_value = stream
        with running(RunControl()):
            with self.assertRaises(ModelResponseError):
                model_request(client, model="offline", messages=[{"role": "user", "content": "x"}], stream=True)
        stream.close.assert_called_once()
        client.chat.completions.create.assert_called_once()

    def test_model_budget_is_shared_and_usage_recorded(self):
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(usage={"prompt_tokens": 8, "completion_tokens": 2})
        control = RunControl(max_model_calls=1)
        with running(control):
            model_request(client, messages=[{"role": "user", "content": "x", "_internal_source": "test"}])
            with self.assertRaises(BudgetExceeded):
                model_request(client, messages=[])
        self.assertEqual(control.input_tokens, 8)
        self.assertNotIn("_internal_source", client.chat.completions.create.call_args.kwargs["messages"][0])

    def test_private_files_are_unreadable_and_child_env_drops_secrets(self):
        from security_runtime import child_environment

        with TemporaryDirectory() as directory, patch.dict("os.environ", {"OTHER_API_KEY": "test", "PATH": "valid"}, clear=True):
            root = Path(directory)
            (root / ".env").write_text("secret", encoding="utf-8")
            self.assertIn("error", files.read_file(root, path=".env"))
            self.assertEqual(child_environment(), {"PATH": "valid"})

    def test_goal_feedback_is_not_user_memory_and_pins_survive_projection(self):
        self.assertFalse(is_user_request({"role": "user", "content": "judge", "_internal_source": "goal"}))
        context = ContextManager()
        context.pins = ["keep API signature"]
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "fix"}]
        prepared = context.prepare(history, [], Mock(), todo=SimpleNamespace(todos=[]))
        self.assertIn("keep API signature", json.dumps(prepared))


if __name__ == "__main__":
    unittest.main()
