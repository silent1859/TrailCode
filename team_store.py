"""PostgreSQL queue and delivery records for one Lead session."""

from uuid import uuid4

from task_board import TaskBoard, TaskRuleError, decode_id, task_id


class TeamStore:
    def __init__(self, journal, db=None):
        self.db = journal.db if db is None else db
        self.session = journal.session_id
        self.board = TaskBoard(self.db, journal.workspace_id, journal.actor_id)

    def register(self, worker, name):
        self.db.execute("INSERT INTO codeagent.team_workers (id, lead_session_id, name, status) VALUES (%s, %s, %s, 'idle')",
                        (worker, self.session, name))

    def worker_status(self, worker, status):
        self.db.execute("UPDATE codeagent.team_workers SET status = %s WHERE id = %s AND lead_session_id = %s",
                        (status, worker, self.session))

    def queue(self, identifier, access):
        ident = decode_id(identifier, "task_")
        job = uuid4()
        with self.db.transaction():
            self.board.lock_workspace()
            self.board.expire_team_jobs()
            self.board.check_team_reservation(ident, None)
            item = self.board.get(identifier)["task"]
            if item["status"] != "pending":
                raise TaskRuleError("Only pending tasks can join the team queue")
            if access == "read_only" and item["verification_command"]:
                raise TaskRuleError("This task requires a command and needs a writable worktree")
            self.db.execute(
                """INSERT INTO codeagent.team_jobs (id, lead_session_id, workspace_id, work_item_id, access, status)
                   VALUES (%s, %s, %s, %s, %s, 'queued')""",
                (job, self.session, self.board.workspace_id, ident, access),
            )
        return job

    def next(self, worker):
        pending = self.db.execute(
            """SELECT 1 FROM codeagent.team_jobs WHERE lead_session_id = %s
               AND (status = 'queued' OR (status = 'running' AND lease_until <= now())) LIMIT 1""", (self.session,),
        ).fetchone()
        if pending is None:
            return None
        with self.db.transaction():
            self.board.lock_workspace()
            self.board.expire_team_jobs()
            row = self.db.execute(
                """SELECT j.id, j.work_item_id, j.access FROM codeagent.team_jobs j
                   JOIN codeagent.work_items w ON (w.workspace_id, w.id) = (j.workspace_id, j.work_item_id)
                   WHERE j.lead_session_id = %s AND j.status = 'queued' AND w.status = 'pending'
                     AND NOT EXISTS (SELECT 1 FROM codeagent.work_item_dependencies d
                       JOIN codeagent.work_items p ON (p.workspace_id, p.id) = (d.workspace_id, d.prerequisite_id)
                       WHERE d.workspace_id = w.workspace_id AND d.work_item_id = w.id AND p.status <> 'completed')
                   ORDER BY j.created_at, j.id LIMIT 1""", (self.session,),
            ).fetchone()
            if row is None:
                return None
            job, ident, access = row
            self.db.execute("UPDATE codeagent.team_jobs SET status = 'running', worker_id = %s WHERE id = %s", (worker, job))
            item = self.board.claim(task_id(ident), team_job=job)["task"]
            self.worker_status(worker, "working")
            return job, access, item

    def renew(self, live_workers):
        with self.db.transaction():
            self.board.lock_workspace()
            self.board.expire_team_jobs()
            self.db.execute(
                """UPDATE codeagent.team_jobs SET lease_until = now() + interval '90 seconds'
                   WHERE lead_session_id = %s AND lease_until > now()
                     AND (status = 'queued' OR (status = 'running' AND worker_id = ANY(%s::uuid[])))""",
                (self.session, live_workers),
            )

    def track(self, job, *, path=None, branch=None, journal=None):
        if journal is None:
            self.db.execute("UPDATE codeagent.team_jobs SET worktree_path = %s, branch = %s WHERE id = %s",
                            (path, branch, job))
        else:
            self.db.execute("UPDATE codeagent.team_jobs SET context_id = %s, audit_task_id = %s WHERE id = %s",
                            (journal.context_id, journal.task_id, job))

    def record_checks(self, job):
        with self.db.transaction():
            self.board.lock_workspace()
            self.db.execute("""INSERT INTO codeagent.team_checks
                               (execution_id, job_id, workspace_id, work_item_id, lead_session_id, command_sha256, fingerprint, passed)
                               SELECT e.id, j.id, j.workspace_id, j.work_item_id, j.lead_session_id,
                                      e.command_sha256, e.workspace_fingerprint, e.exit_code = 0
                               FROM codeagent.team_jobs j JOIN codeagent.tool_executions e ON e.task_id = j.audit_task_id
                               WHERE j.id = %s AND j.status = 'running' AND j.lease_until > now()
                                 AND e.tool_name = 'run_command' AND e.approval_status = 'approved'
                                 AND e.execution_status IN ('succeeded', 'failed') AND e.exit_code IS NOT NULL
                                 AND e.command_sha256 IS NOT NULL AND e.workspace_fingerprint IS NOT NULL
                                 AND e.code_changed = false ON CONFLICT DO NOTHING""", (job,))
            conflicts = self.db.execute("""SELECT a.execution_id, b.execution_id, a.command_sha256 FROM codeagent.team_checks a
                                      JOIN codeagent.team_checks b ON a.lead_session_id = b.lead_session_id
                                       AND a.command_sha256 = b.command_sha256 AND a.fingerprint = b.fingerprint
                                       AND a.passed <> b.passed AND a.resolved_by IS NULL AND b.resolved_by IS NULL
                                      WHERE a.job_id = %s""", (job,)).fetchall()
            if conflicts:
                # Invalidate earlier completion and completed descendants once contradictory evidence becomes known.
                self.db.execute("""WITH RECURSIVE affected(id) AS (
                                      SELECT DISTINCT a.work_item_id FROM codeagent.team_checks a
                                      JOIN codeagent.team_checks b ON a.lead_session_id = b.lead_session_id
                                       AND a.command_sha256 = b.command_sha256 AND a.fingerprint = b.fingerprint
                                       AND a.passed <> b.passed AND a.resolved_by IS NULL AND b.resolved_by IS NULL
                                      WHERE a.lead_session_id = %s
                                      UNION
                                      SELECT d.work_item_id FROM codeagent.work_item_dependencies d
                                      JOIN affected a ON d.prerequisite_id = a.id WHERE d.workspace_id = %s
                                    ) UPDATE codeagent.work_items SET status = 'pending', owner_id = NULL,
                                        claimed_at = NULL, completed_at = NULL, verification_execution_id = NULL
                                      WHERE workspace_id = %s AND id IN (SELECT id FROM affected) AND status = 'completed'""",
                                (self.session, self.board.workspace_id, self.board.workspace_id))
            return conflicts

    def finish(self, job, worker, item, status, content, state):
        ident = decode_id(item["id"], "task_")
        with self.db.transaction():
            self.board.lock_workspace()
            self.board.expire_team_jobs()
            row = self.db.execute("SELECT status FROM codeagent.team_jobs WHERE id = %s AND worker_id = %s", (job, worker)).fetchone()
            if row != ("running",):
                return False
            if status == "completed":
                self.board.complete(item["id"], team_job=job)
            else:
                self.db.execute(
                    """UPDATE codeagent.work_items SET status = 'pending', owner_id = NULL, claimed_at = NULL
                       WHERE workspace_id = %s AND id = %s AND status = 'in_progress' AND owner_id = %s""",
                    (self.board.workspace_id, ident, self.board.actor_id),
                )
            self.db.execute(
                """UPDATE codeagent.team_jobs SET status = %s, content = %s, content_state = %s, ended_at = now()
                   WHERE id = %s""", (status, content, state, job),
            )
            self.worker_status(worker, "idle")
            return True

    def list_jobs(self):
        return self.db.execute(
            """SELECT j.id, j.work_item_id, j.access, j.status, w.name, j.worktree_path, j.branch,
                      j.cleanup_status, j.cleanup_reason, j.integration_commit, j.processes_verified, j.execution_closed_at
               FROM codeagent.team_jobs j LEFT JOIN codeagent.team_workers w ON w.id = j.worker_id
               WHERE j.lead_session_id = %s ORDER BY j.created_at DESC, j.id LIMIT 30""", (self.session,),
        ).fetchall()

    def execution_closed(self, job, worker, verified):
        self.db.execute("""UPDATE codeagent.team_jobs SET execution_closed_at = clock_timestamp(), processes_verified = %s
                           WHERE id = %s AND worker_id = %s AND status IN ('completed', 'review', 'failed', 'cancelled')""",
                        (verified, job, worker))

    def deliveries(self):
        return self.db.execute(
            """WITH ready AS (
                    SELECT j.id, w.name FROM codeagent.team_jobs j LEFT JOIN codeagent.team_workers w ON w.id = j.worker_id
                    WHERE j.lead_session_id = %s AND j.ended_at IS NOT NULL AND j.delivered_at IS NULL
                    ORDER BY j.ended_at, j.id LIMIT 20 FOR UPDATE OF j SKIP LOCKED
                )
                UPDATE codeagent.team_jobs j SET delivered_at = now() FROM ready WHERE j.id = ready.id
                RETURNING j.id, j.work_item_id, j.status, ready.name, j.worktree_path, j.branch, j.context_id, j.content""",
            (self.session,),
        ).fetchall()

    def pending_deliveries(self):
        return self.db.execute(
            """SELECT j.id, j.work_item_id, j.status, w.name, j.worktree_path, j.branch, j.context_id, j.content
               FROM codeagent.team_jobs j LEFT JOIN codeagent.team_workers w ON w.id = j.worker_id
               WHERE j.lead_session_id = %s AND j.ended_at IS NOT NULL AND j.delivered_at IS NULL
               ORDER BY j.ended_at, j.id LIMIT 20""", (self.session,),
        ).fetchall()

    def acknowledge_deliveries(self, jobs):
        self.db.execute(
            """UPDATE codeagent.team_jobs SET delivered_at = now()
               WHERE lead_session_id = %s AND id = ANY(%s::uuid[])
                 AND ended_at IS NOT NULL AND delivered_at IS NULL""", (self.session, jobs),
        )

    def close(self):
        with self.db.transaction():
            self.board.lock_workspace()
            self.db.execute(
                """WITH abandoned AS (
                        UPDATE codeagent.team_jobs SET status = 'cancelled', ended_at = now()
                        WHERE lead_session_id = %s AND status IN ('queued', 'running') RETURNING work_item_id, worker_id
                    )
                    UPDATE codeagent.work_items w SET status = 'pending', owner_id = NULL, claimed_at = NULL
                    FROM abandoned a WHERE a.worker_id IS NOT NULL AND w.workspace_id = %s
                      AND w.id = a.work_item_id AND w.status = 'in_progress'""", (self.session, self.board.workspace_id),
            )
            self.db.execute("UPDATE codeagent.team_workers SET status = 'stopped' WHERE lead_session_id = %s", (self.session,))
