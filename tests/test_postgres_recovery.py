"""Real PostgreSQL checks, enabled only with an explicit test database URL."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
from time import monotonic
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from uuid import uuid4
import unittest
from unittest.mock import MagicMock, patch

from postgres_store import DatabaseError, PostgresJournal, connect
from s08_context_compact import ContextManager
from team_store import TeamStore
from task_board import TaskRuleError


@unittest.skipUnless(os.environ.get("TRAILCODE_TEST_DATABASE_URL"), "Requires isolated PostgreSQL test database")
class PostgresRecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ["TRAILCODE_TEST_DATABASE_URL"]
        with connect(cls.dsn) as db:
            db.initialize()

    def setUp(self):
        self.connection = connect(self.dsn)
        self.db = self.connection.__enter__()
        self.addCleanup(self.connection.__exit__, None, None, None)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace, self.actor = self.db.register_workspace(self.root, "runtime-tests", "tester", uuid4().hex)
        self.journal = PostgresJournal(self.db, self.workspace, self.actor, retain_content=True, verification_receipts=True)
        self.journal.workspace = self.root

    def initial_history(self, name="edit_file", arguments=None):
        call = SimpleNamespace(id=uuid4().hex, function=SimpleNamespace(name=name, arguments=json.dumps(arguments or {})))
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
                   {"role": "assistant", "tool_calls": [{"id": call.id, "type": "function", "function": vars(call.function)}]}]
        context = ContextManager(journal=self.journal)
        self.journal.record_history = context.index
        context.index(history)
        return call, history

    def test_saved_tool_result_repaired_without_reexecution_and_lease_exclusive(self):
        with self.journal.session("offline"):
            with connect(self.dsn) as other:
                competing = PostgresJournal(other, self.workspace, self.actor)
                with self.assertRaises(DatabaseError):
                    competing.restore(str(self.journal.session_id))
            with self.journal.turn("task"):
                call, history = self.initial_history()
                operation = self.journal.tool_requested(call, True)
                self.journal.tool_started(operation, True)
                self.journal.tool_finished(operation, call, {"path": "a.py", "changed": True})
                refs = list(self.journal.record_history.__self__.ref_ids)
        restored = PostgresJournal(self.db, self.workspace, self.actor)
        restored.restore(str(self.journal.session_id))
        with restored.session("offline"):
            self.assertEqual(restored.restored_messages[-1]["tool_call_id"], call.id)
            self.assertTrue(json.loads(restored.restored_messages[-1]["content"])["changed"])
            self.assertEqual([row[0] for row in restored.loaded_records[:3]], refs)
            self.assertEqual(self.db.execute("SELECT count(*) FROM codeagent.tool_executions WHERE id = %s", (operation,)).fetchone()[0], 1)

    def test_write_without_result_is_reconciled_from_actual_content(self):
        from file_checkpoints import digest

        with self.journal.session("offline"), self.journal.turn("task"):
            call, _ = self.initial_history()
            operation = self.journal.tool_requested(call, True)
            self.journal.tool_started(operation, True)
            self.journal.file_intent(operation, {"path": "a.py", "before": None, "intended": digest(b"new")})
            (self.root / "a.py").write_bytes(b"new")
        restored = PostgresJournal(self.db, self.workspace, self.actor)
        restored.workspace = self.root
        restored.restore(str(self.journal.session_id))
        with restored.session("offline"):
            result = json.loads(restored.restored_messages[-1]["content"])
            self.assertEqual(result["status"], "reconciled")
            self.assertEqual((self.root / "a.py").read_bytes(), b"new")

    def test_read_only_expired_attempt_is_requeued_and_late_owner_rejected(self):
        with self.journal.session("offline"):
            store = TeamStore(self.journal)
            first, second = uuid4(), uuid4()
            store.register(first, "first")
            store.register(second, "second")
            item = store.board.create("D")["task"]
            store.queue(item["id"], "read_only")
            old, _, claimed = store.next(first)
            self.db.execute("UPDATE codeagent.team_jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (old,))
            new, _, retried = store.next(second)
            self.assertNotEqual(new, old)
            self.assertEqual(retried["id"], claimed["id"])
            self.assertFalse(store.finish(old, first, claimed, "completed", None, "disabled"))
            self.assertTrue(store.finish(new, second, retried, "completed", None, "disabled"))
            self.assertEqual(store.board.get(item["id"])["task"]["status"], "completed")

    def test_two_connections_can_only_claim_one_ready_item_once(self):
        with self.journal.session("offline"):
            store = TeamStore(self.journal)
            workers = [uuid4(), uuid4()]
            for index, worker in enumerate(workers):
                store.register(worker, str(index))
            item = store.board.create("single")["task"]
            store.queue(item["id"], "read_only")
            barrier = Barrier(2, timeout=5)

            def claim(worker):
                with connect(self.dsn) as db:
                    barrier.wait()
                    return TeamStore(self.journal, db).next(worker)

            with ThreadPoolExecutor(2) as pool:
                assignments = list(pool.map(claim, workers))
            self.assertEqual(sum(value is not None for value in assignments), 1)

    def test_web_request_dedup_snapshot_and_sse_replay(self):
        from http.server import ThreadingHTTPServer
        from urllib.request import urlopen
        from web_runtime import WebService, handler_for

        entered, finish = Event(), Event()

        def execute(run_id, message, service):
            service.emit(run_id, {"kind": "text.delta", "text": message})
            entered.set()
            finish.wait(5)
            service.emit(run_id, {"kind": "run.finished", "status": "completed"})

        service = WebService(self.dsn, self.root, "runtime-tests", "tester", executor=execute)
        self.addCleanup(service.close)
        session = service.create_session()
        first = service.submit(session, "same-request", "hello")
        self.assertTrue(entered.wait(5))
        second = service.submit(session, "same-request", "hello")
        self.assertEqual(first["run_id"], second["run_id"])
        snap = service.snapshot(session)
        text_events = [event for event in snap["runs"][0]["events"] if event["data"]["kind"] == "text.delta"]
        self.assertEqual(text_events[0]["data"]["text"], "hello")
        queue = next(event for event in snap["runs"][0]["events"] if event["data"]["kind"] == "queue.finished")
        self.assertGreaterEqual(queue["data"]["duration_ms"], 0)
        cursor = snap["runs"][0]["cursor"]
        finish.set()
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(service))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=5) as response:
                self.assertIn("TrailCode", response.read().decode("utf-8"))
            url = f"http://127.0.0.1:{server.server_port}/runs/{first['run_id']}/events?after={cursor}"
            with urlopen(url, timeout=8) as response:
                body = response.read().decode("utf-8")
            self.assertIn("run.finished", body)
            self.assertNotIn("hello", body)
        finally:
            server.shutdown()
            server.server_close()

    def test_integrated_entry_has_workflow_and_goal_with_durable_state(self):
        from trailcode import ReplayClient, integrated

        (self.root / "hello.txt").write_text("hello", encoding="utf-8")
        client = ReplayClient([
            {"tool_calls": [{"id": "read-one", "type": "function", "function": {
                "name": "read_file", "arguments": '{"path":"hello.txt"}'}}]},
            {"content": "hello.txt contains hello"},
            {"content": '{"ok":true,"impossible":false,"reason":"实际文件读取成功"}'},
        ])
        request_tools = []
        original = client.create

        def receive(**kwargs):
            request_tools.extend(tool["function"]["name"] for tool in kwargs.get("tools", []))
            return original(**kwargs)

        client.create = receive
        manager = MagicMock()
        manager.__enter__.return_value = client
        inputs = iter(["/goal 检查 hello.txt 内容", "/exit"])
        args = SimpleNamespace(workspace=self.root, skills_dir=[], context_chars=None, context_window=65536, output_tokens=4096, db_check=False,
                               db_init=False, postgres=True, db_save_content=True, workspace_id=uuid4().hex,
                               resume=None, goal_enabled=True, max_model_calls=20, max_tool_calls=20,
                               max_goal_blocks=3, timeout=30, no_stream=True, auto_clean_worktrees=False,
                               input_reader=lambda _: next(inputs))
        environment = {"DEEPSEEK_API_KEY": "offline-test", "CODEAGENT_DATABASE_URL": self.dsn,
                       "CODEAGENT_ORG_ID": "runtime-tests", "CODEAGENT_ACTOR_ID": "tester", "CODEAGENT_AUTO_MEMORY": "off"}
        with patch.dict(os.environ, environment), patch("openai.OpenAI", return_value=manager):
            integrated(args)
        self.assertIn("Workflow", request_tools)
        self.assertIn("load_skill", request_tools)
        self.assertFalse(client.responses)
        state = self.db.execute("""SELECT c.state FROM codeagent.session_checkpoints c JOIN codeagent.sessions s ON s.id = c.session_id
                                  JOIN codeagent.workspaces w ON w.id = s.workspace_id WHERE w.workspace_key = %s""",
                               (args.workspace_id,)).fetchone()[0]
        self.assertEqual(state["goal"]["status"], "achieved")

    def wait_until(self, condition, timeout=5):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            value = condition()
            if value:
                return value
            Event().wait(0.02)
        self.fail("Timed out waiting for background state")

    def test_team_web_approval_remains_available_after_foreground_finishes(self):
        from execution_runtime import RunControl, running
        from team_runtime import TeamRuntime, Worker
        from web_runtime import WebService

        service = WebService(self.dsn, self.root, "runtime-tests", "tester",
                             executor=lambda run, message, web: web.emit(run, {"kind": "run.finished", "status": "completed"}))
        self.addCleanup(service.close)
        session = service.create_session()
        parent = service.submit(session, "parent", "assign work")
        self.wait_until(lambda: service.snapshot(session)["runs"][0]["status"] == "completed")
        journal = PostgresJournal(self.db, service.workspace_id, service.actor, retain_content=True)
        journal.session_id = __import__("uuid").UUID(session)
        team = TeamRuntime(journal, self.dsn, 50000)
        worker = Worker(uuid4(), "reviewer")
        team.store.register(worker.id, worker.name)
        task = team.store.board.create("review")["task"]
        job = team.store.queue(task["id"], "read_only")
        control, result = RunControl(timeout=10), {}

        def execute():
            with running(control), service.team_scope(team, worker, job, control):
                result["approved"] = team.confirm(worker, lambda: False, "edit_file", {"path": "a.py"}, self.root)
                control.outcome = "completed"

        thread = Thread(target=execute)
        thread.start()
        try:
            state = self.wait_until(lambda: next((run for run in service.snapshot(session)["runs"]
                                                 if run["kind"] == "team" and run["pending_approvals"]), None))
            approval = state["pending_approvals"][0]["approval_id"]
            with self.assertRaises(ValueError):
                service.approve(parent["run_id"], approval, True)
            service.approve(state["run_id"], approval, True)
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertTrue(result["approved"])
            state = next(run for run in service.snapshot(session)["runs"] if run["kind"] == "team")
            self.assertEqual(state["status"], "completed")
            self.assertEqual(state["pending_approvals"], [])
        finally:
            control.cancel.set()
            thread.join(5)

    def test_cancel_from_another_service_reaches_running_executor(self):
        from execution_runtime import RunControl, RunStopped
        from web_runtime import WebService

        started, cancelled = Event(), Event()

        def execute(run, message, web):
            control = RunControl(timeout=10)
            with web.lock:
                web.controls[str(run)] = control
            started.set()
            try:
                while not web.stop.wait(0.02):
                    control.check()
            except RunStopped:
                cancelled.set()
                web.emit(run, {"kind": "run.cancelled"})
            finally:
                with web.lock:
                    web.controls.pop(str(run), None)

        owner = WebService(self.dsn, self.root, "runtime-tests", "tester", executor=execute)
        remote = WebService(self.dsn, self.root, "runtime-tests", "tester", executor=execute)
        self.addCleanup(owner.close)
        self.addCleanup(remote.close)
        session = owner.create_session()
        run = owner.submit(session, "cancel", "wait")
        self.assertTrue(started.wait(5))
        remote.cancel(run["run_id"])
        self.assertTrue(cancelled.wait(3))
        self.wait_until(lambda: owner.snapshot(session)["runs"][0]["status"] == "cancelled")

    def test_dag_retry_keeps_downstream_blocked_and_write_task_requires_review(self):
        with self.journal.session("offline"):
            store = TeamStore(self.journal)
            workers = [uuid4(), uuid4()]
            for index, worker in enumerate(workers):
                store.register(worker, f"worker-{index}")
            a = store.board.create("A")["task"]
            b = store.board.create("B", blockedBy=[a["id"]])["task"]
            c = store.board.create("C", blockedBy=[a["id"]])["task"]
            d = store.board.create("D", blockedBy=[b["id"], c["id"]])["task"]
            e = store.board.create("E", blockedBy=[d["id"]])["task"]
            for item in (a, b, c, e):
                store.queue(item["id"], "read_only")
            store.queue(d["id"], "write")
            assignment = store.next(workers[0])
            store.finish(assignment[0], workers[0], assignment[2], "completed", None, "disabled")
            old = store.next(workers[0])
            self.assertEqual(old[2]["subject"], "B")
            self.db.execute("UPDATE codeagent.team_jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (old[0],))
            c_assignment = store.next(workers[1])
            self.assertEqual(c_assignment[2]["subject"], "C")
            store.finish(c_assignment[0], workers[1], c_assignment[2], "completed", None, "disabled")
            retry = store.next(workers[1])
            self.assertEqual(retry[2]["subject"], "B")
            self.assertNotEqual(retry[0], old[0])
            self.assertFalse(store.board.get(d["id"])["task"]["ready"])
            self.assertFalse(store.finish(old[0], workers[0], old[2], "completed", None, "disabled"))
            store.finish(retry[0], workers[1], retry[2], "completed", None, "disabled")
            write = store.next(workers[1])
            self.assertEqual(write[2]["subject"], "D")
            self.db.execute("UPDATE codeagent.team_jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (write[0],))
            self.assertIsNone(store.next(workers[0]))
            self.assertFalse(store.board.get(e["id"])["task"]["ready"])
            self.assertFalse(store.finish(write[0], workers[1], write[2], "completed", None, "disabled"))
            self.assertEqual(self.db.execute("SELECT count(*) FROM codeagent.team_jobs WHERE retry_of = %s", (write[0],)).fetchone()[0], 0)

    def test_torn_write_is_conflict_after_process_is_killed(self):
        script = r'''
import json, os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from execution_runtime import RunControl, running
from file_checkpoints import FileCheckpoints
from postgres_store import PostgresJournal, connect
from s08_context_compact import ContextManager
from s02_tool_use import write_file
root = Path(os.environ["TRAILCODE_CRASH_ROOT"])
with connect(os.environ["TRAILCODE_TEST_DATABASE_URL"]) as db:
    workspace, actor = db.register_workspace(root, "runtime-tests", "tester")
    journal = PostgresJournal(db, workspace, actor, retain_content=True)
    with journal.session("offline"), journal.turn("create a.py"):
        (root / "session.txt").write_text(str(journal.session_id))
        call = SimpleNamespace(id="torn", function=SimpleNamespace(name="write_file", arguments='{"path":"a.py","content":"complete content"}'))
        history = [{"role":"user","content":"create"}, {"role":"assistant","tool_calls":[{"id":call.id,"type":"function","function":vars(call.function)}]}]
        context = ContextManager(journal=journal)
        context.index(history)
        operation = journal.tool_requested(call, True)
        journal.tool_started(operation, True)
        control = RunControl()
        control.operation = operation
        control.checkpoints = FileCheckpoints(root, journal.session_id, control.run_id, journal)
        original_open = Path.open
        class TornFile:
            def __init__(self, file): self.file = file
            def __enter__(self): return self
            def __exit__(self, *args): self.file.close()
            def write(self, data):
                self.file.write(data[:3])
                self.file.flush()
                os.fsync(self.file.fileno())
                os._exit(91)
        def open_file(path, mode="r", *args, **kwargs):
            file = original_open(path, mode, *args, **kwargs)
            return TornFile(file) if path == root / "a.py" and mode == "xb" else file
        with running(control), patch.object(Path, "open", open_file):
            write_file(root, path="a.py", content="complete content")
'''
        environment = dict(os.environ, TRAILCODE_CRASH_ROOT=str(self.root))
        result = subprocess.run([sys.executable, "-B", "-c", script], cwd=Path(__file__).resolve().parents[1],
                                env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        self.assertEqual(result.returncode, 91, result.stderr.decode(errors="replace"))
        self.assertEqual((self.root / "a.py").read_bytes(), b"com")
        with connect(self.dsn) as db:
            workspace, actor = db.register_workspace(self.root, "runtime-tests", "tester")
            journal = PostgresJournal(db, workspace, actor, retain_content=True)
            journal.workspace = self.root
            journal.restore((self.root / "session.txt").read_text())
            with journal.session("offline"):
                recovered = json.loads(journal.restored_messages[-1]["content"])
                self.assertEqual(recovered["status"], "unknown")
                self.assertEqual(recovered["reconciliation"], "conflict")
                self.assertEqual((self.root / "a.py").read_bytes(), b"com")

    def command_receipt(self, command, passed=True):
        call = SimpleNamespace(id=uuid4().hex, function=SimpleNamespace(name="run_command", arguments=json.dumps({"command": command})))
        operation = self.journal.tool_requested(call, True)
        self.journal.tool_started(operation, True)
        from evidence_runtime import code_fingerprint

        result = {"exit_code": 0 if passed else 1, "workdir": str(self.root.resolve()),
                  "workspace_fingerprint": code_fingerprint(self.root), "code_changed_during_command": False}
        self.journal.tool_finished(operation, call, result)
        ref = "src_" + uuid4().hex
        seq = self.db.execute("SELECT coalesce(max(seq), 0) + 1 FROM codeagent.context_messages WHERE context_id = %s", (self.journal.context_id,)).fetchone()[0]
        self.journal.store_messages([(ref, seq, {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)})])
        return operation

    def test_conflicting_reports_reopen_completion_and_require_fresh_check(self):
        with self.journal.session("offline"), self.journal.turn("verify"):
            store = TeamStore(self.journal)
            store.board.workspace = self.root
            worker = uuid4()
            store.register(worker, "checker")
            a = store.board.create("A")["task"]
            b = store.board.create("B")["task"]
            downstream = store.board.create("downstream", blockedBy=[a["id"]])["task"]
            for item in (a, b):
                store.queue(item["id"], "read_only")
            first = store.next(worker)
            passed = self.command_receipt("check", True)
            store.track(first[0], journal=self.journal)
            self.assertEqual(store.record_checks(first[0]), [])
            store.finish(first[0], worker, first[2], "completed", None, "disabled")
            self.assertTrue(store.board.get(downstream["id"])["task"]["ready"])
            second = store.next(worker)
            # Give the second report its own audit task, as real teammates do.
            other_task = uuid4()
            self.db.execute("INSERT INTO codeagent.tasks(id, session_id, turn_number, status) VALUES (%s, %s, 2, 'running')", (other_task, self.journal.session_id))
            original_task = self.journal.task_id
            self.journal.task_id = other_task
            try:
                self.command_receipt("check", False)
                store.track(second[0], journal=self.journal)
            finally:
                self.journal.task_id = original_task
            self.assertTrue(store.record_checks(second[0]))
            store.finish(second[0], worker, second[2], "review", None, "disabled")
            self.assertEqual(store.board.get(a["id"])["task"]["status"], "pending")
            self.assertFalse(store.board.get(downstream["id"])["task"]["ready"])
            store.board.claim(a["id"])
            with self.assertRaises(TaskRuleError):
                store.board.complete(a["id"])
            with self.assertRaises(TaskRuleError):
                store.board.complete(a["id"], f"exec_{passed.hex}")
            fresh = self.command_receipt("check", True)
            store.board.complete(a["id"], f"exec_{fresh.hex}")
            self.assertTrue(store.board.get(downstream["id"])["task"]["ready"])

    def test_cleanup_database_failure_releases_transaction_lock(self):
        from team_runtime import TeamRuntime

        with self.journal.session("offline"):
            runtime = TeamRuntime(self.journal, self.dsn, 50000)
            runtime.workspace = self.root
            worker = uuid4()
            runtime.store.register(worker, "cleaner")
            task = runtime.store.board.create("clean")["task"]
            job = runtime.store.queue(task["id"], "read_only")
            assignment = runtime.store.next(worker)
            runtime.store.finish(job, worker, assignment[2], "completed", None, "disabled")
            runtime.store.execution_closed(job, worker, True)
            self.db.execute("UPDATE codeagent.team_jobs SET integration_commit = 'test', worktree_path = %s WHERE id = %s", (str(self.root), job))
            original = self.db.execute

            def fail_update(sql, params=None):
                if "cleaned_at = CASE" in sql:
                    raise DatabaseError("injected failure")
                return original(sql, params)

            with patch.object(self.db, "execute", side_effect=fail_update), patch("worktree_cleanup.cleanup_worktree", return_value={"status": "cleaned"}), self.assertRaises(DatabaseError):
                runtime.cleanup_worktrees()
            with connect(self.dsn) as other, other.transaction():
                self.assertTrue(other.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", ("cleanup:" + str(job),)).fetchone()[0])

    def test_web_commands_and_undo_use_events_and_web_approval(self):
        from file_checkpoints import FileCheckpoints
        from trailcode import ReplayClient
        from web_runtime import WebService

        args = SimpleNamespace(workspace=self.root, skills_dir=[], context_chars=50000, db_check=False,
                               db_init=False, postgres=True, db_save_content=True, workspace_id=None,
                               resume=None, goal_enabled=True, max_model_calls=20, max_tool_calls=20,
                               max_goal_blocks=3, timeout=20, no_stream=True, auto_clean_worktrees=False)
        client = ReplayClient([])
        manager = MagicMock()
        manager.__enter__.return_value = client
        environment = {"DEEPSEEK_API_KEY": "offline-test", "CODEAGENT_DATABASE_URL": self.dsn,
                       "CODEAGENT_ORG_ID": "runtime-tests", "CODEAGENT_ACTOR_ID": "tester", "CODEAGENT_AUTO_MEMORY": "off"}
        with patch.dict(os.environ, environment), patch("openai.OpenAI", return_value=manager):
            service = WebService(self.dsn, self.root, "runtime-tests", "tester", args)
            try:
                session = service.create_session()
                first = service.submit(session, "pin", "/context pin 保持接口签名")
                self.wait_until(lambda: next(run for run in service.snapshot(session)["runs"] if run["run_id"] == first["run_id"])["status"] == "completed")
                second = service.submit(session, "pins", "/context pins")
                state = self.wait_until(lambda: next((run for run in service.snapshot(session)["runs"]
                                                      if run["run_id"] == second["run_id"] and run["status"] == "completed"), None))
                self.assertIn("保持接口签名", json.dumps(state["events"], ensure_ascii=False))
                target = self.root / "a.py"
                target.write_bytes(b"old")
                checkpoint = FileCheckpoints(self.root, session, "undo-test")
                checkpoint.before(target, b"old", b"new")
                target.write_bytes(b"new")
                checkpoint.after("a.py")
                third = service.submit(session, "undo", "/undo")
                pending = self.wait_until(lambda: next((run for run in service.snapshot(session)["runs"]
                                                       if run["run_id"] == third["run_id"] and run["pending_approvals"]), None))
                self.assertEqual(pending["pending_approvals"][0]["tool"], "undo")
                service.approve(third["run_id"], pending["pending_approvals"][0]["approval_id"], True)
                self.wait_until(lambda: next(run for run in service.snapshot(session)["runs"] if run["run_id"] == third["run_id"])["status"] == "completed")
                self.assertEqual(target.read_bytes(), b"old")
                self.assertEqual(client.responses, [])
            finally:
                service.close()

    def test_recovery_distinguishes_unchanged_file_and_user_conflict(self):
        from file_checkpoints import digest

        for written, expected in ((b"old", "original_present"), (b"manual", "conflict")):
            with self.subTest(content=written):
                journal = PostgresJournal(self.db, self.workspace, self.actor, retain_content=True)
                journal.workspace = self.root
                with journal.session("offline"), journal.turn("edit"):
                    context = ContextManager(journal=journal)
                    call = SimpleNamespace(id=uuid4().hex, function=SimpleNamespace(name="edit_file", arguments="{}"))
                    context.index([{"role": "user", "content": "edit"}, {"role": "assistant", "tool_calls": [
                        {"id": call.id, "type": "function", "function": vars(call.function)}]}])
                    operation = journal.tool_requested(call, True)
                    journal.tool_started(operation, True)
                    journal.file_intent(operation, {"path": "a.py", "before": digest(b"old"), "intended": digest(b"new")})
                    (self.root / "a.py").write_bytes(written)
                recovered = PostgresJournal(self.db, self.workspace, self.actor, retain_content=True)
                recovered.workspace = self.root
                recovered.restore(str(journal.session_id))
                with recovered.session("offline"):
                    result = json.loads(recovered.restored_messages[-1]["content"])
                    self.assertEqual(result["reconciliation"], expected)
                    self.assertEqual((self.root / "a.py").read_bytes(), written)

    def test_three_parallel_dag_branches_wait_for_retried_d(self):
        with self.journal.session("offline"):
            store = TeamStore(self.journal)
            first, second = uuid4(), uuid4()
            store.register(first, "first")
            store.register(second, "second")
            a = store.board.create("A")["task"]
            branches = [store.board.create(name, blockedBy=[a["id"]])["task"] for name in ("B", "C", "D")]
            e = store.board.create("E", blockedBy=[item["id"] for item in branches])["task"]
            for item in (a, *branches, e):
                store.queue(item["id"], "read_only")
            for name in ("A", "B", "C"):
                job, _, item = store.next(first)
                self.assertEqual(item["subject"], name)
                store.finish(job, first, item, "completed", None, "disabled")
            old, _, item = store.next(first)
            self.assertEqual(item["subject"], "D")
            self.db.execute("UPDATE codeagent.team_jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (old,))
            new, _, retried = store.next(second)
            self.assertNotEqual(old, new)
            self.assertFalse(store.board.get(e["id"])["task"]["ready"])
            self.assertFalse(store.finish(old, first, item, "completed", None, "disabled"))
            store.finish(new, second, retried, "completed", None, "disabled")
            self.assertTrue(store.board.get(e["id"])["task"]["ready"])

    def test_context_window_and_pins_restore_from_durable_checkpoint(self):
        from trailcode import ReplayClient, integrated

        client = ReplayClient([])
        manager = MagicMock()
        manager.__enter__.return_value = client
        args = SimpleNamespace(workspace=self.root, skills_dir=[], context_chars=None, context_window=None,
                               output_tokens=4096, db_check=False, db_init=False, postgres=True, db_save_content=True,
                               workspace_id=uuid4().hex, resume=None, goal_enabled=True, max_model_calls=20,
                               max_tool_calls=20, max_goal_blocks=3, timeout=20, no_stream=True, auto_clean_worktrees=False)
        inputs = iter(["/context window 32768", "/context pin preserve API", "/exit"])
        args.input_reader = lambda _: next(inputs)
        environment = {"DEEPSEEK_API_KEY": "offline-test", "CODEAGENT_DATABASE_URL": self.dsn,
                       "CODEAGENT_ORG_ID": "runtime-tests", "CODEAGENT_ACTOR_ID": "tester", "CODEAGENT_AUTO_MEMORY": "off"}
        with patch.dict(os.environ, environment), patch("openai.OpenAI", return_value=manager):
            integrated(args)
            session = self.db.execute("""SELECT s.id FROM codeagent.sessions s JOIN codeagent.workspaces w ON w.id = s.workspace_id
                                        WHERE w.workspace_key = %s""", (args.workspace_id,)).fetchone()[0]
            args.resume = str(session)
            inputs = iter(["/context", "/exit"])
            integrated(args)
            state = self.db.execute("SELECT state FROM codeagent.session_checkpoints WHERE session_id = %s", (session,)).fetchone()[0]
            self.assertEqual(state["context"]["context_window"], 32768)
            inputs = iter(["/context", "/exit"])
            with patch.dict(os.environ, {"DEEPSEEK_MODEL": "other-model"}):
                integrated(args)
        state = self.db.execute("SELECT state FROM codeagent.session_checkpoints WHERE session_id = %s", (session,)).fetchone()[0]
        self.assertEqual(state["context"]["context_window"], 16384)
        self.assertEqual(state["context"]["pins"], ["preserve API"])
        self.assertEqual(client.responses, [])


if __name__ == "__main__":
    unittest.main()
