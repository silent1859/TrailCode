"""Acceptance checks against an explicitly configured, isolated test database."""

from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

import test_postgres_recovery as fixtures
from execution_runtime import RunControl, protocol_messages, running
from file_checkpoints import FileCheckpoints, digest
from memory_evidence import MemoryEvidence
from memory_store import Memory
from postgres_store import DatabaseError, PostgresJournal, PostgresMemories
from s08_context_compact import ContextManager, SUMMARY_FIELDS
from s09_memory import ProjectMemory
from security_runtime import child_environment
from task_board import TaskRuleError
from team_runtime import TeamRuntime, Worker
from trailcode import ReplayClient
import s02_tool_use as files
import s04_hooks as hooks


@skipUnless(os.environ.get("TRAILCODE_TEST_DATABASE_URL"), "Requires isolated PostgreSQL test database")
class OfflineDatabaseTest(TestCase):
    setUpClass = classmethod(fixtures.PostgresRecoveryTest.setUpClass.__func__)
    setUp = fixtures.PostgresRecoveryTest.setUp
    initial_history = fixtures.PostgresRecoveryTest.initial_history
    command_receipt = fixtures.PostgresRecoveryTest.command_receipt

    def test_hybrid_snapshot_covers_full_eligible_workspace_and_excludes_other_workspace(self):
        store = PostgresMemories(self.db, self.workspace, self.actor)
        records = {f"memory-{index:03}": Memory(f"memory-{index:03}", "project", "ordinary record", "fact") for index in range(80)}
        records["memory-079"] = Memory("memory-079", "project", "ordinary record", "authentication regression command")
        store.save(records)
        self.assertTrue(store.flag_review("memory-078", "manual_review", 1))
        self.db.execute("UPDATE codeagent.project_memories SET review_state = 'stale' WHERE workspace_id = %s AND name = 'memory-077'", (self.workspace,))
        other, actor = self.db.register_workspace(self.root / "other", "runtime-tests", "tester", uuid4().hex)
        PostgresMemories(self.db, other, actor).save({"foreign": Memory("foreign", "project", "authentication", "private other-workspace fact")})
        entries, details = store.retrieval_snapshot()
        self.assertEqual(len(entries), 78)
        self.assertIn("memory-079", {item.name for item in entries})
        self.assertNotIn("foreign", details)
        self.assertNotIn("memory-078", details)
        from memory_retrieval import HybridRetriever
        selected, _ = HybridRetriever(mode="bm25").search(entries, "authentication", details)
        self.assertEqual([item.name for item in selected], ["memory-079"])

    def test_hybrid_injection_rechecks_revision_after_model_choice(self):
        from memory_retrieval import HybridRetriever
        store = PostgresMemories(self.db, self.workspace, self.actor)
        item = Memory("login", "project", "login configuration", "old fact")
        store.save({item.name: item})
        memory = ProjectMemory(self.root, store=store, evidence=MemoryEvidence(store, self.root), retriever=HybridRetriever(mode="bm25"))
        def select(*args):
            store.save({item.name: Memory("login", "project", "login configuration", "corrected fact")})
            return "[0]"
        self.assertEqual(memory.recall([{"role": "user", "content": "login configuration"}], select), [])
        self.assertEqual(store.details()[item.name][0], 2)

    @skipUnless(os.environ.get("TRAILCODE_TEST_CREATE_DATABASE"), "Requires permission to create a disposable database")
    def test_upgrade_schema_12_to_13_and_repeated_initialization(self):
        from psycopg.conninfo import make_conninfo
        from psycopg import sql
        from postgres_store import connect, MIGRATIONS

        database = "trailcode_migration_" + uuid4().hex
        self.db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            with connect(make_conninfo(self.dsn, dbname=database)) as isolated:
                directory = Path(__file__).resolve().parent.parent / "sql"
                with isolated.transaction():
                    for name in MIGRATIONS[:12]:
                        isolated.execute((directory / name).read_text(encoding="utf-8"))
                self.assertEqual(isolated.check()[1], 12)
                isolated.initialize()
                isolated.require_schema(13)
                isolated.initialize()
                self.assertEqual(isolated.check()[1], 13)
                self.assertEqual(isolated.execute("SELECT count(*) FROM codeagent.schema_migrations WHERE version = 13").fetchone()[0], 1)
        finally:
            self.db.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))

    def test_actual_connection_loss_blocks_tool_before_file_creation(self):
        from postgres_store import connect

        with connect(self.dsn) as victim, connect(self.dsn) as killer:
            journal = PostgresJournal(victim, self.workspace, self.actor, retain_content=True)
            with self.assertRaises(DatabaseError), journal.session("offline"), journal.turn("interrupted connection"):
                from types import SimpleNamespace
                request = SimpleNamespace(id=uuid4().hex, function=SimpleNamespace(
                    name="write_file", arguments='{"path":"must-not-exist.txt","content":"new"}'))
                control = RunControl()
                control.checkpoints = FileCheckpoints(self.root, journal.session_id, "turn", journal)
                backend = victim.execute("SELECT pg_backend_pid()").fetchone()[0]
                killer.execute("SELECT pg_terminate_backend(%s)", (backend,))
                with running(control), self.assertRaises(DatabaseError):
                    hooks.execute_tool(hooks.HookRegistry(), request, self.root, journal=journal)
                self.assertFalse((self.root / "must-not-exist.txt").exists())

    def test_intent_failure_prevents_file_side_effect(self):
        with self.journal.session("offline"), self.journal.turn("write"):
            call, _ = self.initial_history("write_file", {"path": "new.txt", "content": "new"})
            control = RunControl()
            control.checkpoints = FileCheckpoints(self.root, self.journal.session_id, "turn", self.journal)
            with running(control), patch.object(self.journal, "file_intent", side_effect=DatabaseError("injected")):
                with self.assertRaises(DatabaseError):
                    hooks.execute_tool(hooks.HookRegistry(), call, self.root, journal=self.journal)
            self.assertFalse((self.root / "new.txt").exists())

    def test_integrated_small_window_stops_before_model_and_explains_configuration(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import Mock
        from trailcode import integrated

        client = ReplayClient([])
        client.create = Mock(side_effect=AssertionError("request cannot fit"))
        inputs = iter(["hello", "/exit"])
        args = SimpleNamespace(workspace=self.root, skills_dir=[], context_chars=None, context_window=16384,
            output_tokens=4096, db_check=False, db_init=False, postgres=True, db_save_content=True,
            workspace_id=uuid4().hex, resume=None, goal_enabled=True, max_model_calls=10,
            max_tool_calls=10, max_goal_blocks=3, timeout=10, no_stream=True, auto_clean_worktrees=False,
            input_reader=lambda _: next(inputs))
        environment = {"DEEPSEEK_API_KEY": "offline-dummy", "CODEAGENT_AUTO_MEMORY": "off",
            "CODEAGENT_DATABASE_URL": self.dsn, "CODEAGENT_ORG_ID": "runtime-tests", "CODEAGENT_ACTOR_ID": "tester"}
        output = StringIO()
        with patch.dict(os.environ, environment), patch("openai.OpenAI", return_value=nullcontext(client)), redirect_stdout(output):
            integrated(args)
        client.create.assert_not_called()
        self.assertIn("--context-window", output.getvalue())
        self.assertIn("输入上限 11468", output.getvalue())

    def test_result_save_failure_reconciles_even_with_existing_unknown_message(self):
        with self.journal.session("offline"), self.journal.turn("write"):
            call, history = self.initial_history("write_file", {"path": "new.txt", "content": "new"})
            context = self.journal.record_history.__self__
            control = RunControl()
            control.checkpoints = FileCheckpoints(self.root, self.journal.session_id, "turn", self.journal)
            with running(control), patch.object(self.journal, "tool_finished", side_effect=DatabaseError("injected")):
                with self.assertRaises(DatabaseError):
                    hooks.execute_tool(hooks.HookRegistry(), call, self.root, journal=self.journal)
            history.append({"role": "tool", "tool_call_id": call.id,
                            "content": json.dumps({"status": "unknown", "error": "save failed"})})
            context.index(history)
            unknown_ref = context.ref_ids[-1]
        session = str(self.journal.session_id)
        for count in range(2):
            restored = PostgresJournal(self.db, self.workspace, self.actor, retain_content=True)
            restored.workspace = self.root
            restored.restore(session)
            with restored.session("offline"), patch.object(files, "write_file", side_effect=AssertionError("must not replay")):
                messages = restored.restored_messages
                self.assertEqual(len(messages), 5)
                self.assertEqual(json.loads(protocol_messages(messages)[-1]["content"])["status"], "reconciled")
                self.assertEqual(json.loads(restored.read_record(unknown_ref)[1]["content"])["status"], "unknown")
                self.assertEqual((self.root / "new.txt").read_bytes(), b"new")
        self.assertEqual(self.db.execute("SELECT count(*) FROM codeagent.tool_executions WHERE tool_call_id = %s", (call.id,)).fetchone()[0], 1)

    def test_append_audit_and_source_survive_restore(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        with self.journal.session("offline"), self.journal.turn("preserve encoding"):
            context = ContextManager(journal=self.journal)
            self.journal.record_history = context.index
            history = [{"role": "system", "content": "system"}, {"role": "user", "content": "Keep the original encoding."}]
            context.index(history)
            ref = context.ref_ids[-1]
            context.summary = {field: [] for field in SUMMARY_FIELDS}
            context.summary_through_seq = 2
            self.journal.store_summary(2, context.summary)
            found = context.search_history({"query": "encoding"})
            request = {"id": "search", "type": "function", "function": {"name": "search_context_history", "arguments": '{"query":"encoding"}'}}
            history += [{"role": "assistant", "tool_calls": [request]},
                        {"role": "tool", "tool_call_id": "search", "content": json.dumps(found)}]
            context.prepare(history, [], Mock(), todo=SimpleNamespace(todos=[]))
            result = context.append_summary({"through_seq": 2, "field": "constraints", "text": "Keep the original encoding.",
                                             "evidence_ref": ref, "evidence_quote": "Keep the original encoding."})
            self.assertEqual(result["status"], "appended")
            self.assertEqual(self.db.execute("SELECT action, evidence_ref FROM codeagent.context_summary_changes WHERE context_id = %s", (self.journal.context_id,)).fetchall(), [("append", ref)])
        restored = PostgresJournal(self.db, self.workspace, self.actor, retain_content=True)
        restored.restore(str(self.journal.session_id))
        with restored.session("offline"):
            row = self.db.execute("SELECT content FROM codeagent.context_summaries WHERE context_id = %s", (restored.context_id,)).fetchone()
            self.assertEqual(row[0]["constraints"][0]["source_refs"], [ref])
            self.assertEqual(restored.runtime_state["context"]["summary"], row[0])
            self.assertEqual(restored.read_record(ref)[1]["content"], "Keep the original encoding.")

    def test_stale_file_memory_is_excluded_and_old_review_cannot_overwrite_correction(self):
        store = PostgresMemories(self.db, self.workspace, self.actor)
        path = self.root / "config.py"
        path.write_bytes(b"value = 1\n")
        original = Memory.parse(dict(name="configuration", type="project", description="configuration", body="value is one"))
        source = {"kind": "file", "path": "config.py", "start_line": 1, "end_line": 1, "sha256": sha256(path.read_bytes()).hexdigest()}
        store.save({original.name: original}, evidence={original.name: [source]})
        path.write_bytes(b"value = 2\n")
        memory = ProjectMemory(self.root, store=store, evidence=MemoryEvidence(store, self.root))
        self.assertEqual(memory.recall([{"role": "user", "content": "configuration"}], lambda *args: "[0]"), [])
        self.assertEqual(store.details()[original.name][1], "pending")
        self.assertEqual(store.recall_snapshot()[0], [])
        token, _, _, _, _, revision, *_ = store.claim_review()
        corrected = Memory.parse(dict(name="configuration", type="project", description="configuration", body="value is two"))
        store.save({corrected.name: corrected})
        self.assertFalse(store.finish_review(token, revision, original, [source], "supported"))
        self.assertFalse(store.flag_review(original.name, "file_changed", revision))
        self.assertEqual(store.list()[original.name], corrected)

    def test_wrong_command_and_changed_code_reject_receipts(self):
        from team_store import TeamStore

        with self.journal.session("offline"), self.journal.turn("validate"):
            board = TeamStore(self.journal).board
            board.workspace = self.root
            item = board.create("check", verification_command="required command")["task"]
            board.claim(item["id"])
            wrong = self.command_receipt("other command")
            with self.assertRaises(TaskRuleError):
                board.complete(item["id"], f"exec_{wrong.hex}")
            correct = self.command_receipt("required command")
            (self.root / "changed.py").write_bytes(b"new code")
            with self.assertRaises(TaskRuleError):
                board.complete(item["id"], f"exec_{correct.hex}")
            fresh = self.command_receipt("required command")
            self.assertEqual(board.complete(item["id"], f"exec_{fresh.hex}")["task"]["status"], "completed")

    def test_writable_teammate_integration_main_verification_and_cleanup_gate(self):
        def git(*args):
            return subprocess.run(["git", "-c", "user.name=Runtime Tests", "-c", "user.email=runtime@example.invalid", "-c",
                                   f"core.hooksPath={self.root / '.disabled-hooks'}", *args], cwd=self.root,
                                  env=child_environment(), check=True, capture_output=True, text=True).stdout.strip()
        git("init")
        (self.root / ".gitignore").write_text(".codeagent/\n", encoding="utf-8")
        (self.root / "value.txt").write_bytes(b"1")
        git("add", ".")
        git("commit", "-m", "initial")
        verify = "& '" + sys.executable.replace("'", "''") + "' -c \"from pathlib import Path; assert Path('value.txt').read_text() == '2'\"" if os.name == "nt" else f'"{sys.executable}" -c "from pathlib import Path; assert Path(\'value.txt\').read_text() == \'2\'"'
        client = ReplayClient([
            {"tool_calls": [{"id": "edit", "type": "function", "function": {"name": "edit_file", "arguments": '{"path":"value.txt","old_text":"1","new_text":"2"}'}}]},
            {"content": '{"status":"done","summary":"value.txt:1 updated; main verification required"}'},
        ])
        with self.journal.session("offline"), self.journal.turn("integrate"):
            team = TeamRuntime(self.journal, self.dsn, 50000)
            team.workspace, team.model = self.root.resolve(), "offline"
            team.client_factory = lambda timeout: nullcontext(client)
            def scope(runtime, worker, job, control):
                control.confirm = lambda *args, **kwargs: True
                return nullcontext()
            team.run_scope = scope
            worker = Worker(uuid4(), "writer")
            team.store.register(worker.id, worker.name)
            board = team.store.board
            board.workspace = self.root
            item = board.create("change value", verification_command=verify)["task"]
            downstream = board.create("next step", blockedBy=[item["id"]])["task"]
            job = team.store.queue(item["id"], "write")
            team.run_assignment(team.store, worker, team.store.next(worker.id), lambda: False)
            row = team.list_team()["jobs"][0]
            self.assertEqual(row["status"], "review")
            self.assertTrue(row["processes_verified"])
            worktree = Path(row["worktree"])
            self.assertEqual(worktree.joinpath("value.txt").read_bytes(), b"2")
            self.assertEqual((self.root / "value.txt").read_bytes(), b"1")
            with self.assertRaises(TaskRuleError):
                board.claim(downstream["id"])
            git("-C", str(worktree), "add", "value.txt")
            git("-C", str(worktree), "commit", "-m", "teammate change")
            git("merge", "--ff-only", row["branch"])
            commit = git("rev-parse", "HEAD")
            board.claim(item["id"])
            call, history = self.initial_history("run_command", {"command": verify})
            context = self.journal.record_history.__self__
            control = RunControl()
            with running(control):
                result = hooks.execute_tool(hooks.HookRegistry(), call, self.root, journal=self.journal)
            self.assertEqual(result["exit_code"], 0, result)
            history.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)})
            context.index(history)
            completed = board.complete(item["id"], result["execution_id"])
            self.assertEqual(completed["unblocked"][0]["id"], downstream["id"])
            self.db.execute("UPDATE codeagent.team_jobs SET integration_commit = %s, processes_verified = false WHERE id = %s", (commit, job))
            with patch("worktree_cleanup.cleanup_worktree", side_effect=AssertionError("missing exit proof")):
                team.cleanup_worktrees()
            self.assertEqual(team.list_team()["jobs"][0]["cleanup_reason"], "execution_not_verified")
            self.assertTrue(worktree.exists())
            team.store.execution_closed(job, worker.id, True)
            team.cleanup_worktrees()
            self.assertEqual(team.list_team()["jobs"][0]["cleanup_status"], "cleaned")
            self.assertFalse(worktree.exists())
            self.assertTrue(git("show-ref", "--verify", "refs/heads/" + row["branch"]))
