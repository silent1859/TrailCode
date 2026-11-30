import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread, Timer
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from execution_runtime import ModelResponseError, RunControl, RunStopped, model_request, running
from file_checkpoints import FileCheckpoints
from schema_validation import SchemaDefinitionError, check_schema
import s01_agent_loop as loop
import s02_tool_use as files
from s09_memory import ProjectMemory
from trailcode import ReplayClient


def tool_response(name, arguments, identifier):
    return {"tool_calls": [{"id": identifier, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments)}}]}


class FailureBoundariesTest(unittest.TestCase):
    def test_invalid_arguments_only_get_one_correction_and_skip_rest_of_batch(self):
        first = tool_response("run_command", {}, "first")
        first["tool_calls"].extend(tool_response("run_command", {"command": "valid"}, "skipped")["tool_calls"])
        client = ReplayClient([first, tool_response("run_command", {"command": []}, "second"), {"content": "unreachable"}])
        history = [{"role": "user", "content": "run"}]
        executor = Mock()
        control = RunControl()
        with running(control):
            answer = loop.agent_loop(client, "fake", history, Path.cwd(), tool_executor=executor)
        self.assertIn("纠正一次", answer)
        executor.assert_not_called()
        self.assertEqual(control.model_calls, 2)
        self.assertEqual(control.tool_calls, 2)
        results = [json.loads(message["content"]) for message in history if message["role"] == "tool"]
        self.assertEqual([item["status"] for item in results], ["invalid_arguments", "not_executed", "invalid_arguments"])
        self.assertEqual(results[-1]["corrections_remaining"], 0)

    def test_valid_correction_can_execute(self):
        client = ReplayClient([tool_response("run_command", {}, "bad"),
                               tool_response("run_command", {"command": "check"}, "fixed"), {"content": "done"}])
        executor = Mock(return_value={"exit_code": 0})
        with running(RunControl()):
            answer = loop.agent_loop(client, "fake", [{"role": "user", "content": "run"}], Path.cwd(), tool_executor=executor)
        self.assertEqual(answer, "done")
        executor.assert_called_once()

    def test_unsupported_tool_schema_never_executes(self):
        specification = {"type": "function", "function": {"name": "custom", "parameters": {
            "type": "object", "oneOf": [{"required": ["a"]}, {"required": ["b"]}]}}}
        executor = Mock()
        client = ReplayClient([tool_response("custom", {}, "unsupported")])
        history = [{"role": "user", "content": "run"}]
        answer = loop.agent_loop(client, "fake", history, Path.cwd(), tools=[specification], tool_executor=executor)
        self.assertIn("暂停", answer)
        self.assertFalse(json.loads(history[-1]["content"])["executed"])
        executor.assert_not_called()

    def test_registered_tool_schemas_are_supported(self):
        import background_jobs
        import cron_scheduler
        import s06_subagent
        import s07_skill_loading
        import s08_context_compact
        import task_board
        import team_runtime
        import workflow_runtime
        from mcp_runtime import MCPState, MOCK_SERVERS

        mcp = MCPState([], {})
        mcp_tools = mcp.snapshot({name: factory() for name, factory in MOCK_SERVERS.items()})[0]

        specifications = [*s06_subagent.TOOLS, s07_skill_loading.LOAD_SKILL, s08_context_compact.SOURCE_TOOL,
                          s08_context_compact.CORRECT_SUMMARY_TOOL, s08_context_compact.SEARCH_SOURCE_TOOL,
                          s08_context_compact.APPEND_SUMMARY_TOOL, *task_board.TOOLS, *team_runtime.TOOLS,
                          *cron_scheduler.TOOLS, workflow_runtime.WORKFLOW_TOOL, background_jobs.COMMAND_TOOL, *mcp_tools]
        for specification in specifications:
            with self.subTest(tool=specification["function"]["name"]):
                check_schema(specification["function"]["parameters"])

    def test_emergency_context_failure_pauses_instead_of_escaping(self):
        client = Mock()
        error = RuntimeError("maximum context length")
        error.status_code = 400
        client.chat.completions.create.side_effect = error
        def prepare(*args):
            return args[0]

        prepare.emergency = Mock(side_effect=loop.ContextCapacityError("cannot compact"))
        answer = loop.agent_loop(client, "fake", [{"role": "user", "content": "run"}], Path.cwd(), prepare_request=prepare)
        self.assertIn("紧急上下文整理失败", answer)
        client.chat.completions.create.assert_called_once()

    def test_late_model_reply_after_cancellation_cannot_dispatch(self):
        started, release, finished = Event(), Event(), Event()
        client = ReplayClient([tool_response("run_command", {"command": "must not run"}, "late")])
        create = client.create

        def blocked(**request):
            started.set()
            release.wait(3)
            result = create(**request)
            finished.set()
            return result

        client.create = blocked
        executor, control = Mock(), RunControl()
        timer = Timer(0.1, control.cancel.set)
        timer.start()
        try:
            with running(control), self.assertRaises(RunStopped):
                loop.agent_loop(client, "fake", [{"role": "user", "content": "run"}], Path.cwd(), tool_executor=executor)
            self.assertTrue(started.is_set())
        finally:
            release.set()
            timer.join()
            self.assertTrue(finished.wait(3))
        executor.assert_not_called()

    def test_stream_disconnect_after_text_is_not_retried(self):
        def chunks():
            yield {"choices": [{"delta": {"content": "partial"}, "finish_reason": None}]}
            error = RuntimeError("upstream failed")
            error.status_code = 503
            raise error

        client = Mock()
        client.chat.completions.create.return_value = chunks()
        control = RunControl()
        with running(control), self.assertRaises(ModelResponseError):
            model_request(client, messages=[{"role": "user", "content": "run"}], stream=True)
        client.chat.completions.create.assert_called_once()
        self.assertTrue(any(event["kind"] == "text.incomplete" for event in control.events))

    def test_temporary_preferences_do_not_overwrite_durable_memory(self):
        with TemporaryDirectory() as directory:
            memory = ProjectMemory(directory)
            prompt = Mock(return_value=json.dumps([{"name": "language", "type": "user", "description": "language preference",
                                                    "body": "Use English", "scope": "durable"}]))
            memory.complete([{"role": "user", "content": "以后都用英文"}], prompt)
            self.assertNotIn("恰含", prompt.call_args.args[0])
            self.assertIn("scope", prompt.call_args.args[0])
            prompt.return_value = json.dumps([{"name": "language", "type": "user", "description": "one turn", "body": "Use Chinese", "scope": "turn"}])
            memory.complete([{"role": "user", "content": "这次用中文"}], prompt)
            self.assertEqual(memory.store.list()["language"].body, "Use English")

    def test_undo_handles_second_write_applied_before_checkpoint_confirmation(self):
        for second_applied in (False, True):
            with self.subTest(second_applied=second_applied), TemporaryDirectory() as directory:
                root = Path(directory)
                target = root / "a.py"
                target.write_bytes(b"original")
                control = RunControl()
                control.checkpoints = FileCheckpoints(root, "session", "turn")
                with running(control):
                    files.edit_file(root, path="a.py", old_text="original", new_text="first")
                control.checkpoints.before(target, b"first", b"second")
                if second_applied:
                    target.write_bytes(b"second")
                restored = FileCheckpoints.latest(root, "session")
                self.assertEqual(restored.undo(lambda _: True)["status"], "undone")
                self.assertEqual(target.read_bytes(), b"original")

    def test_undo_resumes_if_process_stops_after_restoring_a_file(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            control = RunControl()
            checkpoint = FileCheckpoints(root, "session", "turn")
            control.checkpoints = checkpoint
            for name in ("a.py", "b.py"):
                (root / name).write_bytes(b"old")
            with running(control):
                for name in ("a.py", "b.py"):
                    files.edit_file(root, path=name, old_text="old", new_text="new")
            real_save = checkpoint.save
            count = 0

            def interrupted_save():
                nonlocal count
                count += 1
                if count == 2:
                    raise KeyboardInterrupt()
                real_save()

            with patch.object(checkpoint, "save", side_effect=interrupted_save), self.assertRaises(KeyboardInterrupt):
                checkpoint.undo(lambda _: True)
            self.assertEqual((root / "a.py").read_bytes(), b"old")
            self.assertEqual((root / "b.py").read_bytes(), b"new")
            restored = FileCheckpoints.latest(root, "session")
            self.assertEqual(restored.undo(lambda _: True)["status"], "undone")
            self.assertEqual((root / "b.py").read_bytes(), b"old")

    def test_shell_timeout_uses_remaining_turn_budget(self):
        control = RunControl(timeout=0.5)
        with TemporaryDirectory() as directory, running(control), patch("evidence_runtime.code_fingerprint", return_value="same"), \
                patch("background_jobs.run_background_process", return_value={"status": "succeeded"}) as execute:
            loop.run_command("check", Path(directory))
        self.assertLessEqual(execute.call_args.args[3], 0.5)

    def test_headless_replay_records_configuration_and_actual_loaded_skills(self):
        from trailcode import run_task

        with TemporaryDirectory() as directory:
            root = Path(directory)
            task, replay = root / "task.txt", root / "replay.json"
            task.write_text("say done", encoding="utf-8")
            replay.write_text('[{"content":"done"}]', encoding="utf-8")
            args = SimpleNamespace(workspace=root, task_file=task, replay=replay, output=root / "output",
                                   max_model_calls=3, max_tool_calls=4, timeout=10, context_chars=10000,
                                   allow_tool=None, goal=None)
            result = run_task(args)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["loaded_skills"], [])
            self.assertGreater(len(result["runtime_files"]), 1)
            self.assertEqual(result["budgets"]["model_calls"], 3)
            self.assertTrue((args.output / "result.json").is_file())

    def test_retrieval_evaluation_exposes_synonym_and_injection_limits(self):
        from retrieval_eval import evaluate

        suite = {"cases": [
            {"id": "synonym", "count": 80, "query": "sign-in failure", "relevant": ["memory-074"],
             "entries": [{"index": 74, "description": "authentication regression", "body": "check login"}]},
            {"id": "oversized", "count": 1, "query": "login", "relevant": ["memory-000"],
             "entries": [{"index": 0, "description": "login", "body": "details " * 400}]}
        ]}
        report = evaluate(suite)
        rows = {(row["case"], row["strategy"]): row for row in report["cases"]}
        self.assertEqual(rows["synonym", "keyword_order"]["candidate_recall"], 0)
        self.assertEqual(rows["oversized", "keyword_order"]["selection_recall_at_5"], 1)
        self.assertEqual(rows["oversized", "keyword_order"]["injected_recall_at_5"], 0)

    def test_automatic_team_reporting_stops_after_three_failed_attempts(self):
        from contextlib import nullcontext
        from threading import Lock
        from team_notifications import listen_for_team_results

        ready, exhausted = Event(), Event()
        ready.set()
        team = SimpleNamespace(results_ready=ready, collect_messages=lambda: [{"role": "user", "content": "report"}],
                               acknowledge_messages=Mock())
        journal = Mock()
        journal.turn.side_effect = lambda *args: nullcontext()
        attempts = []

        def fail(*args, **kwargs):
            from execution_runtime import CURRENT_RUN

            attempts.append(CURRENT_RUN.get().max_model_calls)
            if len(attempts) == 3:
                exhausted.set()
            raise ModelResponseError("injected")

        with listen_for_team_results(team, Lock(), lambda timeout: nullcontext(Mock()), fail,
                                     "fake", Path.cwd(), [], journal):
            self.assertTrue(exhausted.wait(6))
            Event().wait(0.2)
            self.assertEqual(attempts, [1, 1, 1])
            team.acknowledge_messages.assert_not_called()


@unittest.skipUnless(os.environ.get("TRAILCODE_TEST_PROCESS_TREE"), "Requires permission to stop owned OS process trees")
class ProcessCleanupTest(unittest.TestCase):
    def test_cancelling_shell_stops_its_child_tree(self):
        from background_jobs import run_background_process

        with TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "parent.py"
            script.write_text("import subprocess, sys, pathlib, time\n"
                              "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                              "pathlib.Path('child.pid').write_text(str(child.pid))\ntime.sleep(60)\n", encoding="utf-8")
            if os.name == "nt":
                command = "& '" + sys.executable.replace("'", "''") + "' parent.py"
            else:
                import shlex
                command = shlex.quote(sys.executable) + " parent.py"
            cancel, result = Event(), {}
            worker = Thread(target=lambda: result.update(run_background_process(command, root, cancel, 15)))
            worker.start()
            try:
                deadline = monotonic() + 8
                while not (root / "child.pid").exists() and worker.is_alive() and monotonic() < deadline:
                    cancel.wait(0.05)
                self.assertTrue((root / "child.pid").exists(), result)
                child = int((root / "child.pid").read_text())
            finally:
                cancel.set()
                worker.join(12)
            self.assertFalse(worker.is_alive())
            self.assertEqual(result["status"], "cancelled", result)
            if os.name == "nt":
                probe = subprocess.run(["tasklist", "/fi", f"PID eq {child}", "/fo", "csv", "/nh"], capture_output=True, text=True)
                self.assertNotIn(f'"{child}"', probe.stdout)
            else:
                with self.assertRaises(ProcessLookupError):
                    os.kill(child, 0)


if __name__ == "__main__":
    unittest.main()
