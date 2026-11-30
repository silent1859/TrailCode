"""A durable PamuCode-style task board scoped to one PostgreSQL workspace."""

import json
import re
from uuid import UUID, uuid4

from memory_store import contains_secret
from postgres_store import command_hash


MAX_PAGE = 50
MAX_DEPENDENCIES = 20
TASK_STATUSES = {"pending", "in_progress", "completed"}
UUID_HEX = re.compile(r"[0-9a-f]{32}")


def tool(name, description, properties, required=()):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {
            "type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False,
        },
    }}


TASK_ID = {"type": "string", "description": "An existing task ID returned by the task board"}
TOOLS = [
    tool("create_task", "Create a persistent task, optionally blocked by existing tasks.", {
        "subject": {"type": "string", "minLength": 1, "maxLength": 200},
        "description": {"type": "string", "maxLength": 4000},
        "blockedBy": {"type": "array", "items": TASK_ID, "maxItems": MAX_DEPENDENCIES},
        "verification_command": {"type": "string", "description": "Exact approved command required before completion, when needed"},
    }, ("subject",)),
    tool("list_tasks", "List workspace tasks, owners, dependencies, and which pending tasks are ready.", {
        "status": {"type": "string", "enum": sorted(TASK_STATUSES)},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE, "default": 25},
        "offset": {"type": "integer", "minimum": 0, "default": 0},
    }),
    tool("get_task", "Read a persistent task and its full details.", {"task_id": TASK_ID}, ("task_id",)),
    tool("claim_task", "Claim a ready pending task for the current actor.", {"task_id": TASK_ID}, ("task_id",)),
    tool("complete_task", "Complete a task you own and report the downstream tasks that became ready.", {
        "task_id": TASK_ID,
        "verification_id": {"type": "string", "description": "execution_id from a successful run_command when a verification command is specified"},
    }, ("task_id",)),
]
PARAMETERS = {item["function"]["name"]: item["function"]["parameters"] for item in TOOLS}


WORK_ITEM_QUERY = """
    SELECT w.id, w.subject, w.description, w.status, w.owner_id, w.verification_command,
           w.verification_execution_id, w.created_by, w.created_at, w.claimed_at, w.completed_at,
           ARRAY(SELECT d.prerequisite_id FROM codeagent.work_item_dependencies d
                 WHERE d.workspace_id = w.workspace_id AND d.work_item_id = w.id ORDER BY d.prerequisite_id),
           ARRAY(SELECT d.prerequisite_id FROM codeagent.work_item_dependencies d
                 JOIN codeagent.work_items p ON p.workspace_id = d.workspace_id AND p.id = d.prerequisite_id
                 WHERE d.workspace_id = w.workspace_id AND d.work_item_id = w.id AND p.status <> 'completed'
                 ORDER BY d.prerequisite_id)
    FROM codeagent.work_items w
"""


class TaskRuleError(ValueError):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def decode_id(value, prefix):
    if not isinstance(value, str) or not value.startswith(prefix) or not UUID_HEX.fullmatch(value[len(prefix):]):
        raise TaskRuleError(f"Expected a registered {prefix} identifier")
    return UUID(hex=value[len(prefix):])


def task_id(value):
    return f"task_{value.hex}"


def text(value, field, max_length, *, multiline=False, empty=False):
    if not isinstance(value, str):
        raise TaskRuleError(f"'{field}' must be a string")
    value = value.strip()
    allowed = "\t\r\n" if multiline else ""
    if (len(value) > max_length or (not value and not empty)
            or any(not char.isprintable() and char not in allowed for char in value)):
        raise TaskRuleError(f"Invalid '{field}' (maximum {max_length} characters)")
    if contains_secret(value):
        raise TaskRuleError(f"'{field}' resembles a credential")
    return value


def record(row, *, details=False):
    ident, subject, description, status, owner, command, execution, creator, created, claimed, completed, deps, blockers = row
    task = {
        "id": task_id(ident), "subject": subject, "status": status, "owner": owner,
        "blockedBy": [task_id(item) for item in deps], "unfinished_dependencies": [task_id(item) for item in blockers],
        "ready": status == "pending" and not blockers,
    }
    if details:
        task.update(
            description=description, verification_command=command, created_by=creator, created_at=created.isoformat(),
            claimed_at=claimed.isoformat() if claimed else None,
            completed_at=completed.isoformat() if completed else None,
            verification_id=f"exec_{execution.hex}" if execution else None,
        )
    return task


class TaskBoard:
    def __init__(self, db, workspace_id, actor_id):
        self.db, self.workspace_id, self.actor_id = db, workspace_id, actor_id
        self.handlers = {
            "create_task": self.create, "list_tasks": self.list, "get_task": self.get,
            "claim_task": self.claim, "complete_task": self.complete,
        }

    def row(self, ident):
        row = self.db.execute(WORK_ITEM_QUERY + " WHERE w.workspace_id = %s AND w.id = %s",
                              (self.workspace_id, ident)).fetchone()
        if row is None:
            raise TaskRuleError("Task was not found in this workspace")
        return row

    def lock_workspace(self):
        self.db.execute("SELECT id FROM codeagent.workspaces WHERE id = %s FOR UPDATE",
                        (self.workspace_id,)).fetchone()

    def create(self, subject, description="", blockedBy=(), verification_command=None):
        subject = text(subject, "subject", 200)
        description = text(description, "description", 4_000, multiline=True, empty=True)
        if verification_command is not None:
            verification_command = text(verification_command, "verification_command", 2_000, multiline=True)
        if not isinstance(blockedBy, (tuple, list)) or len(blockedBy) > MAX_DEPENDENCIES:
            raise TaskRuleError(f"'blockedBy' must contain at most {MAX_DEPENDENCIES} task IDs")
        deps = list(dict.fromkeys(decode_id(item, "task_") for item in blockedBy))
        ident = uuid4()
        with self.db.transaction():
            self.lock_workspace()
            if deps:
                present = {row[0] for row in self.db.execute(
                    "SELECT id FROM codeagent.work_items WHERE workspace_id = %s AND id = ANY(%s)",
                    (self.workspace_id, deps),
                )}
                missing = [task_id(item) for item in deps if item not in present]
                if missing:
                    raise TaskRuleError("Dependencies must already exist in this workspace", missing=missing)
            self.db.execute(
                """INSERT INTO codeagent.work_items
                   (workspace_id, id, subject, description, created_by, verification_command)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (self.workspace_id, ident, subject, description, self.actor_id, verification_command),
            )
            for dependency in deps:
                self.db.execute(
                    """INSERT INTO codeagent.work_item_dependencies (workspace_id, work_item_id, prerequisite_id)
                       VALUES (%s, %s, %s)""", (self.workspace_id, ident, dependency),
                )
            return {"task": record(self.row(ident), details=True)}

    def list(self, status=None, limit=25, offset=0):
        if status is not None and (not isinstance(status, str) or status not in TASK_STATUSES):
            raise TaskRuleError("Invalid task status")
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
            raise TaskRuleError(f"'limit' must be an integer between 1 and {MAX_PAGE}")
        if type(offset) is not int or not 0 <= offset <= 2_147_483_647:
            raise TaskRuleError("'offset' must be a non-negative integer within range")
        rows = self.db.execute(WORK_ITEM_QUERY + """
            WHERE w.workspace_id = %s AND (%s::text IS NULL OR w.status = %s)
            ORDER BY w.created_at, w.id LIMIT %s OFFSET %s
        """, (self.workspace_id, status, status, limit + 1, offset)).fetchall()
        return {"tasks": [record(row) for row in rows[:limit]],
                "next_offset": offset + limit if len(rows) > limit else None}

    def get(self, task_id):
        return {"task": record(self.row(decode_id(task_id, "task_")), details=True)}

    def expire_team_jobs(self):
        self.db.execute(
            """WITH stale AS (
                    SELECT id, work_item_id, status FROM codeagent.team_jobs
                    WHERE workspace_id = %s AND status IN ('queued', 'running') AND lease_until <= now()
                ), released AS (
                    UPDATE codeagent.team_jobs j SET status = 'failed', ended_at = now()
                    FROM stale WHERE j.id = stale.id AND j.lease_until <= now()
                    RETURNING stale.work_item_id, stale.status
                )
                UPDATE codeagent.work_items w SET status = 'pending', owner_id = NULL, claimed_at = NULL
                FROM released WHERE w.workspace_id = %s AND w.id = released.work_item_id
                  AND w.status = 'in_progress' AND released.status = 'running'""", (self.workspace_id, self.workspace_id),
        )
        self.db.execute(
            """INSERT INTO codeagent.team_jobs
                   (id, lead_session_id, workspace_id, work_item_id, access, status, attempt, retry_of)
               SELECT gen_random_uuid(), j.lead_session_id, j.workspace_id, j.work_item_id, j.access,
                      'queued', j.attempt + 1, j.id
               FROM codeagent.team_jobs j JOIN codeagent.work_items w
                 ON w.workspace_id = j.workspace_id AND w.id = j.work_item_id
               WHERE j.workspace_id = %s AND j.status = 'failed' AND j.lease_until <= now()
                 AND j.access = 'read_only' AND j.attempt < 3 AND w.status = 'pending'
                 AND NOT EXISTS (SELECT 1 FROM codeagent.team_jobs n WHERE n.retry_of = j.id)
                 AND NOT EXISTS (SELECT 1 FROM codeagent.team_jobs a
                                 WHERE a.workspace_id = j.workspace_id AND a.work_item_id = j.work_item_id
                                   AND a.status IN ('queued', 'running'))
               ON CONFLICT DO NOTHING""", (self.workspace_id,),
        )

    def check_team_reservation(self, ident, team_job):
        row = self.db.execute(
            """SELECT id FROM codeagent.team_jobs WHERE workspace_id = %s AND work_item_id = %s
               AND status IN ('queued', 'running')""", (self.workspace_id, ident),
        ).fetchone()
        if (row[0] if row else None) != team_job:
            raise TaskRuleError("Task is reserved by a team job")

    def claim(self, task_id, *, team_job=None):
        ident = decode_id(task_id, "task_")
        with self.db.transaction():
            self.lock_workspace()
            self.expire_team_jobs()
            self.check_team_reservation(ident, team_job)
            current = record(self.row(ident))
            if current["status"] != "pending":
                raise TaskRuleError("Only pending tasks can be claimed", status=current["status"], owner=current["owner"])
            if current["unfinished_dependencies"]:
                raise TaskRuleError("Task is blocked by unfinished dependencies", blocked_by=current["unfinished_dependencies"])
            self.db.execute(
                """UPDATE codeagent.work_items SET status = 'in_progress', owner_id = %s, claimed_at = now()
                   WHERE workspace_id = %s AND id = %s""", (self.actor_id, self.workspace_id, ident),
            )
            return {"task": record(self.row(ident), details=True)}

    def verify_execution(self, verification_id, command, claimed_at):
        if verification_id is None:
            if command is not None:
                raise TaskRuleError("Complete the required validation command first", verification_command=command)
            return None
        ident = decode_id(verification_id, "exec_")
        digest = command_hash(command) if command is not None else None
        entry = self.db.execute(
            """SELECT e.id, e.workdir, e.workspace_fingerprint, e.code_changed FROM codeagent.tool_executions e
               JOIN codeagent.tasks t ON t.id = e.task_id
               JOIN codeagent.sessions s ON s.id = t.session_id
               WHERE e.id = %s AND s.workspace_id = %s AND s.actor_id = %s
                 AND e.tool_name = 'run_command' AND e.approval_status = 'approved'
                 AND e.execution_status = 'succeeded' AND e.exit_code = 0 AND e.result_ref IS NOT NULL
                 AND e.started_at >= %s AND (%s::text IS NULL OR e.command_sha256 = %s)""",
            (ident, self.workspace_id, self.actor_id, claimed_at, digest, digest),
        ).fetchone()
        if entry is None:
            raise TaskRuleError("Verification must reference your successful approved command after claiming this task")
        from execution_runtime import CURRENT_RUN
        from evidence_runtime import code_fingerprint

        control = CURRENT_RUN.get()
        root = getattr(self, "workspace", None) or (control.checkpoints.workspace if control and control.checkpoints else None)
        if root is not None:
            from pathlib import Path

            if (entry[1] != str(Path(root).resolve()) or not entry[2] or entry[3]
                    or code_fingerprint(root) != entry[2]):
                raise TaskRuleError("Validation receipt does not match the current code; run the required command again")
        return ident

    def complete(self, task_id, verification_id=None, *, team_job=None):
        ident = decode_id(task_id, "task_")
        with self.db.transaction():
            self.lock_workspace()
            self.expire_team_jobs()
            conflicts = self.db.execute("""SELECT DISTINCT a.lead_session_id, a.command_sha256, a.fingerprint FROM codeagent.team_checks a
                                           JOIN codeagent.team_checks b ON a.lead_session_id = b.lead_session_id
                                            AND a.command_sha256 = b.command_sha256 AND a.fingerprint = b.fingerprint
                                            AND a.passed <> b.passed AND a.resolved_by IS NULL AND b.resolved_by IS NULL
                                           WHERE a.workspace_id = %s AND (a.work_item_id = %s OR b.work_item_id = %s)""",
                                        (self.workspace_id, ident, ident)).fetchall()
            if conflicts and verification_id is None:
                raise TaskRuleError("Conflicting teammate evidence requires a fresh verification receipt")
            self.check_team_reservation(ident, team_job)
            row = self.row(ident)
            current = record(row, details=True)
            if current["status"] != "in_progress" or current["owner"] != self.actor_id:
                raise TaskRuleError("Only the current owner may complete an in-progress task")
            if current["unfinished_dependencies"]:
                raise TaskRuleError("Dependencies require review before this task can complete",
                                    blocked_by=current["unfinished_dependencies"])
            execution = self.verify_execution(verification_id, current["verification_command"], row[9])
            for lead, command, fingerprint in conflicts:
                latest = self.db.execute("""SELECT max(e.finished_at) FROM codeagent.team_checks c
                                            JOIN codeagent.tool_executions e ON e.id = c.execution_id
                                            WHERE c.lead_session_id = %s AND c.command_sha256 = %s
                                              AND c.fingerprint = %s AND c.resolved_by IS NULL""",
                                         (lead, command, fingerprint)).fetchone()[0]
                fresh = self.db.execute("""SELECT e.id FROM codeagent.tool_executions e
                                            JOIN codeagent.tasks t ON t.id = e.task_id
                                            JOIN codeagent.sessions s ON s.id = t.session_id
                                            WHERE s.workspace_id = %s AND s.actor_id = %s
                                              AND e.command_sha256 = %s AND e.started_at > %s
                                              AND e.started_at >= %s AND e.approval_status = 'approved'
                                              AND e.execution_status = 'succeeded' AND e.exit_code = 0
                                              AND e.result_ref IS NOT NULL AND e.code_changed = false
                                            ORDER BY e.finished_at DESC LIMIT 1""",
                                        (self.workspace_id, self.actor_id, command, latest, row[9])).fetchone()
                if fresh is None:
                    raise TaskRuleError("Each conflicting check requires a fresh successful verification receipt")
                self.verify_execution(f"exec_{fresh[0].hex}", None, row[9])
                self.db.execute("""UPDATE codeagent.team_checks SET resolved_by = %s
                                   WHERE lead_session_id = %s AND command_sha256 = %s
                                     AND fingerprint = %s AND resolved_by IS NULL""",
                                (fresh[0], lead, command, fingerprint))
            self.db.execute(
                """UPDATE codeagent.work_items SET status = 'completed', completed_at = now(), verification_execution_id = %s
                   WHERE workspace_id = %s AND id = %s""", (execution, self.workspace_id, ident),
            )
            downstream = self.db.execute(WORK_ITEM_QUERY + """
                WHERE w.workspace_id = %s AND w.status = 'pending'
                  AND EXISTS (SELECT 1 FROM codeagent.work_item_dependencies d
                              WHERE d.workspace_id = w.workspace_id AND d.work_item_id = w.id AND d.prerequisite_id = %s)
                  AND NOT EXISTS (SELECT 1 FROM codeagent.work_item_dependencies d
                              JOIN codeagent.work_items p ON p.workspace_id = d.workspace_id AND p.id = d.prerequisite_id
                              WHERE d.workspace_id = w.workspace_id AND d.work_item_id = w.id AND p.status <> 'completed')
                ORDER BY w.created_at, w.id LIMIT %s
            """, (self.workspace_id, ident, MAX_PAGE + 1)).fetchall()
            return {"task": record(self.row(ident), details=True),
                    "unblocked": [record(candidate) for candidate in downstream[:MAX_PAGE]],
                    "unblocked_truncated": len(downstream) > MAX_PAGE}

    def dispatch(self, call, _workspace):
        name = call.function.name
        params = PARAMETERS[name]
        try:
            args = json.loads(call.function.arguments)
        except json.JSONDecodeError:
            return {"error": "Tool arguments must be valid JSON"}
        if (not isinstance(args, dict) or not set(params["required"]) <= args.keys()
                or args.keys() - params["properties"].keys() or any(value is None for value in args.values())):
            return {"error": "Unexpected, missing, or null task arguments"}
        try:
            return self.handlers[name](**args)
        except TaskRuleError as exc:
            return {"error": str(exc), **exc.details}
