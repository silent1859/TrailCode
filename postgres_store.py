"""Optional PostgreSQL storage for the CLI; all queries are application-owned."""

from collections import defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

from memory_store import BACKUPS_KEPT, Memory, contains_secret


MIGRATIONS = (
    "001_initial.sql", "002_work_items.sql", "003_background_commands.sql", "004_summary_changes.sql",
    "005_cron_scheduler.sql", "006_subagent_delegations.sql", "007_agent_teams.sql",
    "008_memory_evidence.sql",
    "009_execution_recovery.sql",
    "010_web_runs.sql",
    "011_team_evidence.sql",
    "012_web_team_runs.sql",
    "013_evidence_and_cleanup.sql",
)
SCHEMA_VERSION = len(MIGRATIONS)
MAX_SQL_CONTENT_BYTES = 16_384
_DB_EVENT = ContextVar("trailcode_db_event", default=False)


class DatabaseError(RuntimeError):
    """A database failure safe to display without its connection string."""


def check_key(value, label):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 160 or not value.strip().isprintable():
        raise DatabaseError(f"请设置有效的 {label}。")
    return value.strip()


def command_hash(command):
    return sha256(command.strip().encode("utf-8")).hexdigest()


def summary_refs(summary):
    return sorted({ref for items in summary.values() for item in items for ref in item["source_refs"]})


@contextmanager
def connect(dsn):
    if not dsn or not dsn.strip():
        raise DatabaseError("请在本地设置 CODEAGENT_DATABASE_URL。")
    try:
        import psycopg
        from psycopg.types.json import Jsonb
    except ImportError:
        raise DatabaseError("请先安装 requirements-postgres.txt 中的依赖。") from None

    try:
        with psycopg.connect(dsn, autocommit=True, connect_timeout=5, application_name="simple-codeagent") as conn:
            yield PostgresStore(conn, psycopg.Error, Jsonb)
    except psycopg.Error as exc:
        raise DatabaseError(f"PostgreSQL 连接或操作失败（{exc.sqlstate or type(exc).__name__}）。") from None


class PostgresStore:
    def __init__(self, connection, error_type, jsonb):
        self.connection = connection
        self.error_type = error_type
        self.jsonb = jsonb

    def execute(self, sql, params=None):
        from time import monotonic
        from execution_runtime import CURRENT_RUN, EVENT_WRITING

        started = monotonic()
        try:
            return self.connection.execute(sql, params)
        except self.error_type as exc:
            raise DatabaseError(f"PostgreSQL 操作失败（{exc.sqlstate or type(exc).__name__}）。") from None
        finally:
            control = CURRENT_RUN.get()
            if control and not _DB_EVENT.get() and not EVENT_WRITING.get():
                token = _DB_EVENT.set(True)
                try:
                    control.event("database.query", duration_ms=(monotonic() - started) * 1000,
                                  command=sql.strip().split()[0])
                finally:
                    _DB_EVENT.reset(token)

    @contextmanager
    def transaction(self):
        try:
            with self.connection.transaction():
                yield
        except self.error_type as exc:
            raise DatabaseError(f"PostgreSQL 事务失败（{exc.sqlstate or type(exc).__name__}）。") from None

    def check(self):
        version, installed = self.execute(
            "SELECT current_setting('server_version'), to_regclass('codeagent.schema_migrations') IS NOT NULL"
        ).fetchone()
        schema = self.execute("SELECT max(version) FROM codeagent.schema_migrations").fetchone()[0] if installed else None
        return version, schema

    def initialize(self):
        with self.transaction():
            self.execute("SELECT pg_advisory_xact_lock(749420111)")
            _, current = self.check()
            if current is not None and not 1 <= current <= SCHEMA_VERSION:
                raise DatabaseError("数据库的 Code Agent Schema 版本与程序不匹配。")
            migration_dir = Path(__file__).with_name("sql")
            for filename in MIGRATIONS[current or 0:]:
                self.execute((migration_dir / filename).read_text(encoding="utf-8"))

    def require_schema(self, minimum=1):
        _, version = self.check()
        if version is None or version < minimum:
            raise DatabaseError("Code Agent Schema 需要初始化或升级，请先运行 --db-init。")
        if version > SCHEMA_VERSION:
            raise DatabaseError("数据库的 Code Agent Schema 版本与程序不匹配。")

    def register_workspace(self, workspace, organization, actor, workspace_key=None):
        organization = check_key(organization, "CODEAGENT_ORG_ID")
        actor = check_key(actor, "CODEAGENT_ACTOR_ID")
        workspace = Path(workspace).resolve()
        key = (check_key(workspace_key, "--workspace-id") if workspace_key is not None
               else sha256(os.path.normcase(str(workspace)).encode("utf-8")).hexdigest())
        with self.transaction():
            workspace_id = self.execute(
                """INSERT INTO codeagent.workspaces (id, organization_key, workspace_key, label)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (organization_key, workspace_key) DO UPDATE SET label = EXCLUDED.label
                   RETURNING id""", (uuid4(), organization, key, workspace.name or "workspace"),
            ).fetchone()[0]
            self.execute(
                """INSERT INTO codeagent.workspace_actors (workspace_id, actor_id) VALUES (%s, %s)
                   ON CONFLICT (workspace_id, actor_id) DO UPDATE SET last_seen_at = now()""",
                (workspace_id, actor),
            )
        return workspace_id, actor


class PostgresMemories:
    def __init__(self, db, workspace_id, actor_id):
        self.db, self.workspace_id, self.actor_id = db, workspace_id, actor_id

    def list(self):
        rows = self.db.execute(
            """SELECT name, type, description, body FROM codeagent.project_memories
               WHERE workspace_id = %s ORDER BY name""", (self.workspace_id,),
        )
        return {name: Memory.parse(dict(name=name, type=kind, description=desc, body=body))
                for name, kind, desc, body in rows}

    def save(self, records, *, expected=None, backup=False, evidence=None):
        with self.db.transaction():
            self.db.execute("SELECT id FROM codeagent.workspaces WHERE id = %s FOR UPDATE", (self.workspace_id,))
            previous = self.list()
            if expected is not None and previous != expected:
                raise ValueError("Project memories changed since they were read")
            if previous == records:
                return
            if backup:
                self.db.execute(
                    "INSERT INTO codeagent.memory_backups (workspace_id, records) VALUES (%s, %s)",
                    (self.workspace_id, self.db.jsonb([asdict(item) for item in previous.values()])),
                )
                self.db.execute(
                    """DELETE FROM codeagent.memory_backups WHERE workspace_id = %s AND id IN (
                           SELECT id FROM codeagent.memory_backups WHERE workspace_id = %s ORDER BY id DESC OFFSET %s
                       )""", (self.workspace_id, self.workspace_id, BACKUPS_KEPT),
                )
            for name, item in records.items():
                if not isinstance(item, Memory) or name != item.name or Memory.parse(asdict(item)) != item:
                    raise ValueError("Invalid memory record")
                if previous.get(name) == item:
                    continue
                sources = (evidence or {}).get(name, [])
                self.db.execute(
                    """INSERT INTO codeagent.project_memories AS m
                       (workspace_id, name, type, description, body, updated_by, evidence, review_state)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (workspace_id, name) DO UPDATE SET type = EXCLUDED.type,
                           description = EXCLUDED.description, body = EXCLUDED.body,
                           updated_by = EXCLUDED.updated_by, updated_at = now(), revision = m.revision + 1,
                           evidence = EXCLUDED.evidence, review_state = EXCLUDED.review_state,
                           review_reason = NULL, review_ref = NULL, review_requested_at = NULL,
                           review_token = NULL, review_lease_until = NULL, review_attempts = 0""",
                    (self.workspace_id, name, item.type, item.description, item.body, self.actor_id,
                     self.db.jsonb(sources), "supported" if sources else "unverified"),
                )
            removed = sorted(previous.keys() - records.keys())
            if removed:
                self.db.execute(
                    "DELETE FROM codeagent.project_memories WHERE workspace_id = %s AND name = ANY(%s)",
                    (self.workspace_id, removed),
                )

    def details(self, names=None):
        rows = self.db.execute(
            """SELECT name, revision, review_state, evidence FROM codeagent.project_memories
               WHERE workspace_id = %s AND (%s::text[] IS NULL OR name = ANY(%s))""",
            (self.workspace_id, names, names),
        ).fetchall()
        return {name: (revision, state, sources) for name, revision, state, sources in rows}

    def recall_snapshot(self, terms=()):
        rows = self.db.execute(
            """SELECT name, type, description, body, revision, review_state, evidence FROM codeagent.project_memories
               WHERE workspace_id = %s AND review_state NOT IN ('pending', 'stale')
               ORDER BY (SELECT count(*) FROM unnest(%s::text[]) AS term
                         WHERE strpos(lower(name || ' ' || description), term) > 0) DESC, name LIMIT 64""",
            (self.workspace_id, list(terms)),
        ).fetchall()
        entries, details = [], {}
        for name, kind, description, body, revision, state, sources in rows:
            entries.append(Memory.parse(dict(name=name, type=kind, description=description, body=body)))
            details[name] = revision, state, sources
        return entries, details

    def retrieval_snapshot(self):
        """Both retrieval branches see all eligible rows from one authoritative query."""
        rows = self.db.execute(
            """SELECT name, type, description, body, revision, review_state, evidence FROM codeagent.project_memories
               WHERE workspace_id = %s AND review_state NOT IN ('pending', 'stale') ORDER BY name""",
            (self.workspace_id,),
        ).fetchall()
        entries, details = [], {}
        for name, kind, description, body, revision, state, sources in rows:
            entries.append(Memory.parse(dict(name=name, type=kind, description=description, body=body)))
            details[name] = revision, state, sources
        return entries, details

    def flag_review(self, name, reason, revision, ref_id=None):
        return self.db.execute(
            """UPDATE codeagent.project_memories SET review_state = 'pending', review_reason = %s, review_ref = %s,
                   review_requested_at = now(), review_token = NULL, review_lease_until = NULL, review_attempts = 0
               WHERE workspace_id = %s AND name = %s AND revision = %s
                 AND (review_state <> 'pending' OR (review_attempts >= 3 AND review_lease_until <= now())
                      OR (%s::text IS NOT NULL AND review_ref IS DISTINCT FROM %s))
               RETURNING name""", (reason, ref_id, self.workspace_id, name, revision, ref_id, ref_id),
        ).fetchone() is not None

    def claim_review(self):
        token = uuid4()
        row = self.db.execute(
            """WITH ready AS (
                    SELECT name FROM codeagent.project_memories WHERE workspace_id = %s AND updated_by = %s
                      AND review_state = 'pending' AND review_attempts < 3
                      AND (review_lease_until IS NULL OR review_lease_until <= now())
                    ORDER BY review_requested_at, name LIMIT 1 FOR UPDATE SKIP LOCKED
                ) UPDATE codeagent.project_memories m SET review_token = %s, review_lease_until = now() + interval '2 minutes',
                     review_attempts = m.review_attempts + 1
                FROM ready WHERE m.workspace_id = %s AND m.name = ready.name
                RETURNING m.name, m.type, m.description, m.body, m.revision, m.evidence, m.review_reason, m.review_ref""",
            (self.workspace_id, self.actor_id, token, self.workspace_id),
        ).fetchone()
        return (token, *row) if row is not None else None

    def finish_review(self, token, revision, item, evidence, outcome):
        with self.db.transaction():
            self.db.execute("SELECT id FROM codeagent.workspaces WHERE id = %s FOR UPDATE", (self.workspace_id,))
            changed = self.db.execute(
                """UPDATE codeagent.project_memories SET description = %s, body = %s, evidence = %s,
                       review_state = %s, revision = revision + 1, updated_at = now(), review_token = NULL,
                       review_lease_until = NULL, review_reason = NULL, review_ref = NULL,
                       review_requested_at = NULL, review_attempts = 0
                   WHERE workspace_id = %s AND name = %s AND revision = %s AND review_token = %s
                   RETURNING name""", (item.description, item.body, self.db.jsonb(evidence),
                                          "stale" if outcome == "stale" else "supported", self.workspace_id,
                                          item.name, revision, token),
            ).fetchone()
            if changed:
                self.db.execute(
                    "INSERT INTO codeagent.memory_reviews (workspace_id, name, revision, outcome) VALUES (%s, %s, %s, %s)",
                    (self.workspace_id, item.name, revision, outcome),
                )
            return changed is not None


class PostgresJournal:
    def __init__(self, db, workspace_id, actor_id, *, retain_content=False, verification_receipts=False):
        self.db, self.workspace_id, self.actor_id = db, workspace_id, actor_id
        self.retain_content = retain_content
        self.verification_receipts = verification_receipts
        self.session_id, self.context_id = uuid4(), uuid4()
        self.task_id = None
        self.turn_number = 0
        self.responded = False
        self._result_operations = defaultdict(deque)
        self.record_history = None
        self.runtime_state = {}
        self.state_providers = {}
        self.restored_messages = None
        self.loaded_records = []
        self._leased = False
        self.workspace = None

    def lease(self):
        if not self._leased:
            acquired = self.db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (str(self.session_id),)).fetchone()[0]
            if not acquired:
                raise DatabaseError("该会话仍由另一个执行进程持有。")
            self._leased = True

    def save_checkpoint(self):
        if not self.retain_content:
            return
        state = {name: provider() for name, provider in self.state_providers.items()}
        content, status = self.content(state)
        if status != "stored":
            raise DatabaseError("会话检查点无法安全保存，请缩小状态内容。")
        self.db.execute("""INSERT INTO codeagent.session_checkpoints(session_id, state) VALUES (%s, %s)
                           ON CONFLICT(session_id) DO UPDATE SET state = EXCLUDED.state, updated_at = now()""",
                        (self.session_id, content))

    def event(self, event):
        if self.task_id is None:
            return
        content, status = self.content(event)
        self.db.execute("INSERT INTO codeagent.run_events(task_id, kind, data, content_state) VALUES (%s, %s, %s, %s)",
                        (self.task_id, event["kind"], content, status))

    def file_intent(self, operation, evidence):
        self.db.execute("UPDATE codeagent.tool_executions SET file_evidence = %s WHERE id = %s AND task_id = %s",
                        (self.db.jsonb(evidence), operation, self.task_id))

    def restore(self, session_id):
        from uuid import UUID

        try:
            identifier = UUID(session_id)
        except ValueError:
            raise DatabaseError("无效的会话 ID。") from None
        row = self.db.execute("""SELECT s.id, c.id, s.retain_content FROM codeagent.sessions s
                                 JOIN codeagent.agent_contexts c ON c.session_id = s.id
                                 WHERE s.id = %s AND s.workspace_id = %s AND s.actor_id = %s""",
                              (identifier, self.workspace_id, self.actor_id)).fetchone()
        if row is None or not row[2]:
            raise DatabaseError("会话不存在、归属不同或未开启正文保存。")
        self.session_id, self.context_id, self.retain_content = row
        self.lease()
        rows = self.db.execute("SELECT ref_id, seq, content, role FROM codeagent.context_messages WHERE context_id = %s ORDER BY seq",
                               (self.context_id,)).fetchall()
        messages = []
        for ref, seq, content, role in rows:
            if seq != len(messages) + 1:
                raise DatabaseError("会话消息序号不连续，无法安全恢复。")
            message = content or {"role": "user", "content": f"[记录 {ref} 的正文未保留]", "_internal_source": "missing"}
            messages.append(message)
            self.loaded_records.append((ref, seq, message))
        state = self.db.execute("SELECT state FROM codeagent.session_checkpoints WHERE session_id = %s", (self.session_id,)).fetchone()
        self.runtime_state = state[0] if state else {}
        # A summary edit can commit just before the process loses its checkpoint.
        # Restore that durable revision rather than silently reverting to an older one.
        summary = self.db.execute("""SELECT through_seq, content FROM codeagent.context_summaries
                                     WHERE context_id = %s ORDER BY through_seq DESC LIMIT 1""",
                                  (self.context_id,)).fetchone()
        if summary is not None:
            context_state = self.runtime_state.setdefault("context", {})
            context_state.update(summary=summary[1], through=summary[0] if summary[1] is not None else 0)
        self.turn_number = self.db.execute("SELECT coalesce(max(turn_number), 0) FROM codeagent.tasks WHERE session_id = %s",
                                           (self.session_id,)).fetchone()[0]
        self.repair_history(messages)
        self.restored_messages = messages

    def repair_history(self, messages):
        """Complete interrupted tool batches without replaying an operation."""
        pending = []
        known = {}
        for message in messages:
            if message.get("tool_calls"):
                pending.extend(message["tool_calls"])
            if message["role"] == "tool":
                known[message["tool_call_id"]] = message
        for call in pending:
            previous = None
            if call["id"] in known:
                try:
                    previous = json.loads(known[call["id"]]["content"])
                except (TypeError, ValueError):
                    previous = {}
                if not isinstance(previous, dict) or previous.get("status") != "unknown":
                    continue
            row = self.db.execute("""SELECT e.result, e.execution_status, e.file_evidence, e.task_id
                                     FROM codeagent.tool_executions e JOIN codeagent.tasks t ON t.id = e.task_id
                                     WHERE t.session_id = %s AND e.tool_call_id = %s ORDER BY e.requested_at DESC LIMIT 1""",
                                  (self.session_id, call["id"])).fetchone()
            if row and row[0] is not None:
                result = row[0]
            elif row and row[1] in {"started", "interrupted", "succeeded", "failed"}:
                result = {"status": "unknown", "error": "执行结果未完整保存，继续前需核验", "file_evidence": row[2]}
                if row[2] and self.workspace is not None:
                    from file_checkpoints import digest
                    from security_runtime import check_data_path

                    try:
                        path = check_data_path(self.workspace, Path(self.workspace) / row[2]["path"])
                        actual = digest(path.read_bytes()) if path.exists() else None
                        state = "expected_present" if actual == row[2]["intended"] else (
                            "original_present" if actual == row[2]["before"] else "conflict")
                        result["reconciliation"] = state
                        if state == "expected_present":
                            result.update(status="reconciled", error=None, path=row[2]["path"],
                                          observation="恢复时核验预期内容已存在，未重复执行写入")
                    except (OSError, ValueError, KeyError):
                        result["reconciliation"] = "unavailable"
            else:
                result = {"status": "not_executed", "error": "上轮中断，调用未执行"}
            if previous == result:
                continue
            # Place the result directly after its assistant batch, before later user messages.
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result, ensure_ascii=False),
                             "_internal_source": "recovery", "_recovered_tool_name": call["function"]["name"]})
        # Persist repaired message order transactionally, preserving all original source references.
        if len(messages) != len(self.loaded_records):
            old_by_identity = {id(message): ref for ref, _, message in self.loaded_records}
            last_task = self.db.execute("SELECT id FROM codeagent.tasks WHERE session_id = %s ORDER BY turn_number DESC LIMIT 1",
                                        (self.session_id,)).fetchone()[0]
            # Existing sequence numbers are evidence coordinates. Append missing results durably,
            # while the restored in-memory codec groups them with their original batch.
            extra = [m for m in messages if id(m) not in old_by_identity]
            self.task_id = last_task
            start = len(self.loaded_records)
            records = [(f"src_{uuid4().hex}", start + index + 1, m) for index, m in enumerate(extra)]
            self.store_messages(records)
            self.loaded_records.extend(records)
            self.task_id = None
            # ContextManager keeps persistent source coordinates separately from API ordering.
        self.db.execute("UPDATE codeagent.tasks SET status = 'interrupted', ended_at = now() WHERE session_id = %s AND status = 'running'",
                        (self.session_id,))

    def content(self, value):
        if not self.retain_content:
            return None, "disabled"
        text = json.dumps(value, ensure_ascii=False)
        if "\x00" in text or "\\u0000" in text or contains_secret(text) or contains_secret(str(value)):
            return None, "redacted"
        if len(text.encode("utf-8")) > MAX_SQL_CONTENT_BYTES:
            return None, "oversized"
        return self.db.jsonb(value), "stored"

    @contextmanager
    def session(self, model):
        self.lease()
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO codeagent.sessions (id, workspace_id, actor_id, model, retain_content) VALUES (%s, %s, %s, %s, %s) ON CONFLICT(id) DO UPDATE SET ended_at = NULL",
                (self.session_id, self.workspace_id, self.actor_id, model, self.retain_content),
            )
            self.db.execute("INSERT INTO codeagent.agent_contexts (id, session_id) VALUES (%s, %s) ON CONFLICT(id) DO NOTHING",
                            (self.context_id, self.session_id))
        print(f"[PostgreSQL] 会话 {self.session_id}")
        try:
            yield
        finally:
            self.save_checkpoint()
            self.db.execute("UPDATE codeagent.sessions SET ended_at = now() WHERE id = %s", (self.session_id,))
            self.db.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (str(self.session_id),))
            self._leased = False

    @contextmanager
    def turn(self, query, *, parent_execution=None):
        task_id = uuid4()
        self.turn_number += 1
        payload, _ = self.content(query)
        with self.db.transaction():
            self.db.execute(
                """INSERT INTO codeagent.tasks (id, session_id, turn_number, request_text, status)
                   VALUES (%s, %s, %s, %s, 'running')""",
                (task_id, self.session_id, self.turn_number, query if payload is not None else None),
            )
            if parent_execution is not None:
                self.db.execute(
                    """INSERT INTO codeagent.subagent_delegations
                       (parent_execution_id, child_session_id, child_context_id, child_task_id)
                       VALUES (%s, %s, %s, %s)""",
                    (parent_execution, self.session_id, self.context_id, task_id),
                )
        self.task_id, self.responded = task_id, False
        status = "incomplete"
        try:
            yield
            if self.responded:
                status = "responded"
        except KeyboardInterrupt:
            status = "interrupted"
            raise
        except BaseException:
            status = "failed"
            raise
        finally:
            self.task_id = None
            self._result_operations.clear()
            self.db.execute("UPDATE codeagent.tasks SET status = %s, ended_at = now() WHERE id = %s", (status, task_id))

    @contextmanager
    def delegate(self, model, query, parent_execution):
        if parent_execution is None or self.task_id is None:
            raise DatabaseError("子 Agent 缺少主 Agent 的任务调用记录。")
        child = PostgresJournal(self.db, self.workspace_id, self.actor_id, retain_content=self.retain_content,
                                verification_receipts=True)
        with child.session(model), child.turn(query, parent_execution=parent_execution):
            yield child

    def model_call(self):
        self.db.execute("UPDATE codeagent.tasks SET model_calls = model_calls + 1 WHERE id = %s", (self.task_id,))

    def store_messages(self, records):
        linked = []
        with self.db.transaction():
            for ref_id, seq, message in records:
                content, state = self.content(message)
                call_id = message.get("tool_call_id")
                self.db.execute(
                    """INSERT INTO codeagent.context_messages
                       (context_id, session_id, task_id, seq, ref_id, role, tool_call_id, content, content_state)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (self.context_id, self.session_id, self.task_id, seq, ref_id, message["role"], call_id, content, state),
                )
                if call_id is not None and self._result_operations.get(call_id):
                    pending = self._result_operations[call_id]
                    offset = sum(item == call_id for item in linked)
                    if offset < len(pending):
                        self.db.execute("UPDATE codeagent.tool_executions SET result_ref = %s WHERE id = %s",
                                        (ref_id, pending[offset]))
                        linked.append(call_id)
                if "_background_operation" in message:
                    self.db.execute(
                        """UPDATE codeagent.tool_executions AS e SET result_ref = %s
                           FROM codeagent.tasks AS t
                           WHERE e.task_id = t.id AND t.session_id = %s AND e.id = %s::uuid
                             AND e.background_status IN ('succeeded', 'failed', 'cancelled', 'timed_out')
                             AND e.result_ref IS NULL""",
                        (ref_id, self.session_id, message["_background_operation"]),
                    )
        for call_id in linked:
            self._result_operations[call_id].popleft()

    def store_summary(self, through_seq, summary):
        content, state = self.content(summary)
        with self.db.transaction():
            self.db.execute(
                """INSERT INTO codeagent.context_summaries
                   (context_id, session_id, task_id, through_seq, source_refs, content, content_state)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (self.context_id, self.session_id, self.task_id, through_seq, summary_refs(summary), content, state),
            )
            self.db.execute("UPDATE codeagent.agent_contexts SET summary_through_seq = %s WHERE id = %s",
                            (through_seq, self.context_id))

    def store_summary_change(self, through_seq, summary, action, previous, updated, evidence_ref):
        content, state = self.content(summary)
        change, change_state = self.content({"before": previous, "after": updated})
        with self.db.transaction():
            changed = self.db.execute(
                """UPDATE codeagent.context_summaries SET source_refs = %s, content = %s, content_state = %s
                   WHERE context_id = %s AND through_seq = %s RETURNING through_seq""",
                (summary_refs(summary), content, state, self.context_id, through_seq),
            ).fetchone()
            if changed is None:
                raise DatabaseError("要更正的上下文摘要不存在。")
            self.db.execute(
                """INSERT INTO codeagent.context_summary_changes
                   (context_id, through_seq, session_id, task_id, item_id, action, evidence_ref, content, content_state)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (self.context_id, through_seq, self.session_id, self.task_id, updated["item_id"],
                 action, evidence_ref, change, change_state),
            )

    def read_record(self, ref_id):
        return self.db.execute(
            """SELECT seq, content FROM codeagent.context_messages
               WHERE context_id = %s AND ref_id = %s AND content_state = 'stored'""",
            (self.context_id, ref_id),
        ).fetchone()

    def tool_requested(self, call, permission_required):
        operation = uuid4()
        try:
            raw_arguments = json.loads(call.function.arguments)
        except json.JSONDecodeError:
            raw_arguments = call.function.arguments
        arguments, _ = self.content(raw_arguments)
        self.db.execute(
            """INSERT INTO codeagent.tool_executions
               (id, task_id, tool_call_id, tool_name, arguments, approval_required, approval_status, execution_status)
               VALUES (%s, %s, %s, %s, %s, %s, %s, 'requested')""",
            (operation, self.task_id, call.id, call.function.name, arguments, permission_required,
             "pending" if permission_required else "not_required"),
        )
        if self.verification_receipts and call.function.name == "run_command" and isinstance(raw_arguments, dict):
            command = raw_arguments.get("command")
            if isinstance(command, str) and command.strip() and not contains_secret(command):
                self.db.execute("UPDATE codeagent.tool_executions SET command_sha256 = %s WHERE id = %s",
                                (command_hash(command), operation))
        return operation

    def tool_blocked(self, operation, call, result):
        denied = result.get("status") == "permission_denied"
        approver = self.actor_id if denied and not result.get("policy_denied") else None
        self.db.execute(
            """UPDATE codeagent.tool_executions SET approval_status = %s, approver_id = %s,
                   decided_at = now(), execution_status = 'not_executed', finished_at = now() WHERE id = %s""",
            ("denied" if denied else "blocked", approver, operation),
        )
        self._result_operations[call.id].append(operation)

    def tool_started(self, operation, approval_required):
        self.db.execute(
            """UPDATE codeagent.tool_executions SET approval_status = %s, approver_id = %s,
                   decided_at = now(), execution_status = 'started', started_at = now() WHERE id = %s""",
            ("approved" if approval_required else "not_required", self.actor_id if approval_required else None, operation),
        )

    def tool_finished(self, operation, call, result):
        exit_code = result.get("exit_code")
        success = not result.get("error") and (exit_code is None or exit_code == 0)
        if self.verification_receipts and call.function.name == "run_command" and success and exit_code == 0:
            result["execution_id"] = f"exec_{operation.hex}"
        content, state = self.content(result)
        self.db.execute(
            """UPDATE codeagent.tool_executions SET execution_status = %s, exit_code = %s,
                   finished_at = now(), result = %s, result_state = %s, workdir = %s,
                   workspace_fingerprint = %s, code_changed = %s WHERE id = %s""",
            ("succeeded" if success else "failed", exit_code, content, state, result.get("workdir"),
             result.get("workspace_fingerprint"), result.get("code_changed_during_command"), operation),
        )
        self._result_operations[call.id].append(operation)
        if self.verification_receipts and call.function.name == "run_command" and success and exit_code == 0:
            result["execution_id"] = f"exec_{operation.hex}"

    def tool_interrupted(self, operation):
        self.db.execute(
            """UPDATE codeagent.tool_executions SET execution_status = 'interrupted', finished_at = now()
               WHERE id = %s""", (operation,),
        )

    def start_background(self, operation, job_id):
        self.db.execute(
            "UPDATE codeagent.tool_executions SET background_job_id = %s, background_status = 'running' WHERE id = %s",
            (job_id, operation),
        )

    def finish_background(self, operation, result, dsn):
        status = result["status"]
        execution_status = {"succeeded": "succeeded", "cancelled": "interrupted"}.get(status, "failed")
        content, content_state = self.content(result)
        # Workers use independent connections to keep foreground transactions isolated.
        with connect(dsn) as db:
            db.execute("SET statement_timeout = 5000")
            stored = db.execute(
                """UPDATE codeagent.tool_executions SET background_status = %s, execution_status = %s,
                       exit_code = %s, finished_at = now(), background_result = %s, background_content_state = %s
                   WHERE id = %s AND background_status = 'running' RETURNING id""",
                (status, execution_status, result.get("exit_code"), content, content_state, operation),
            ).fetchone()
            if stored is None:
                raise DatabaseError("后台作业执行记录不存在或已结束。")
