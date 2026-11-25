"""Workspace-scoped, bounded evidence for PostgreSQL project memories."""

from hashlib import sha256
import json
from uuid import UUID

from memory_store import contains_secret
from s02_tool_use import workspace_path
from task_board import tool


EXCERPT_CHARS = 600
MAX_FILE_BYTES = 1_048_576
MAX_EVIDENCE = 3
TOOLS = (
    tool("read_memory_evidence", "Read a bounded source excerpt for a project memory by name and source index.", {
        "name": {"type": "string"}, "index": {"type": "integer", "minimum": 0, "default": 0},
    }, ("name",)),
    tool("flag_memory_review", "Queue one project memory for background review after an observed contradiction or user correction.", {
        "name": {"type": "string"}, "reason": {"type": "string", "enum": ["contradiction", "user_correction"]},
        "ref_id": {"type": "string", "description": "Optional current-turn run_command or read_file result reference."},
    }, ("name", "reason")),
)


def safe_excerpt(text):
    return text[:EXCERPT_CHARS] if isinstance(text, str) and not contains_secret(text) else ""


def file_snapshot(workspace, path, start, end):
    try:
        if contains_secret(path):
            return None
        target = workspace_path(workspace, path)
        if not target.is_file():
            return None
        with target.open("rb") as file:
            raw = file.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            return None
        lines = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n").split("\n")
        if not 1 <= start <= end <= len(lines):
            return None
        return sha256(raw).hexdigest(), lines[start - 1:end]
    except (OSError, RuntimeError, ValueError):
        return None


class MemoryEvidence:
    def __init__(self, store, workspace, journal=None):
        self.store, self.workspace, self.journal = store, workspace, journal

    @property
    def scope(self):
        return self.store.workspace_id, self.store.actor_id

    def archive(self, ref_id):
        return self.store.db.execute(
            """SELECT m.role, m.content FROM codeagent.context_messages m
               JOIN codeagent.sessions s ON s.id = m.session_id
               WHERE s.workspace_id = %s AND s.actor_id = %s AND m.ref_id = %s AND m.content_state = 'stored'""",
            (*self.scope, ref_id),
        ).fetchone()

    def user_source(self):
        if self.journal is None or self.journal.task_id is None:
            return None
        row = self.store.db.execute(
            """SELECT ref_id, content->>'content' FROM codeagent.context_messages
               WHERE task_id = %s AND context_id = %s AND role = 'user' AND content_state = 'stored'
                 AND NOT (content ? '_background_operation' OR content ? '_team_event') ORDER BY seq LIMIT 1""",
            (self.journal.task_id, self.journal.context_id),
        ).fetchone()
        return row if row is not None and safe_excerpt(row[1]) else None

    def catalog(self, turn_messages):
        selected = []
        original = self.user_source()
        if original is not None:
            ref, excerpt = original
            selected.append(({"kind": "user", "ref_id": ref}, {"kind": "user", "excerpt": safe_excerpt(excerpt)}))
        rows = self.store.db.execute(
            """WITH related AS (
                    SELECT %s::uuid AS id UNION ALL SELECT d.child_task_id FROM codeagent.subagent_delegations d
                    JOIN codeagent.tool_executions p ON p.id = d.parent_execution_id WHERE p.task_id = %s
                    UNION ALL SELECT audit_task_id FROM codeagent.team_jobs WHERE lead_session_id = %s
                    AND id = ANY(%s::uuid[]) AND status IN ('completed', 'review')
                ) SELECT e.id, e.tool_name, e.result_ref, m.content, e.arguments, e.command_sha256
                FROM codeagent.tool_executions e LEFT JOIN codeagent.context_messages m ON m.ref_id = e.result_ref
                WHERE e.task_id IN (SELECT id FROM related) AND e.execution_status = 'succeeded'
                  AND ((e.tool_name = 'read_file' AND m.content_state = 'stored')
                       OR (e.tool_name = 'run_command' AND e.approval_status = 'approved' AND e.exit_code = 0
                           AND e.command_sha256 IS NOT NULL AND e.result_ref IS NOT NULL))
                ORDER BY e.finished_at DESC, e.id LIMIT 8""", (
                    self.journal.task_id, self.journal.task_id, self.journal.session_id,
                    [UUID(message["_team_event"]) for message in turn_messages if "_team_event" in message],
                ),
        ).fetchall()
        for ident, name, ref, message, arguments, digest in rows:
            payload = json.loads(message["content"]) if message is not None else {}
            if name == "run_command":
                hint = safe_excerpt((arguments or {}).get("command", ""))
                excerpt = safe_excerpt(payload.get("stdout", "") or payload.get("stderr", ""))
                if hint or excerpt:
                    selected.append(({"kind": "execution", "execution_id": str(ident), "ref_id": ref, "sha256": digest},
                                     {"kind": "execution", "command": hint, "exit_code": 0, "excerpt": excerpt}))
                continue
            lines, path = payload.get("lines", [])[:4], payload.get("path")
            if not lines or not isinstance(path, str):
                continue
            start, end = lines[0]["line"], lines[-1]["line"]
            current = file_snapshot(self.workspace, path, start, end)
            if current is None or current[1] != [line["text"] for line in lines]:
                continue
            excerpt = safe_excerpt("\n".join(current[1]))
            if excerpt:
                descriptor = {"kind": "file", "path": path, "start_line": start, "end_line": end,
                              "sha256": current[0], "ref_id": ref}
                selected.append((descriptor, {"kind": "file", "path": path, "start_line": start, "end_line": end,
                                             "excerpt": excerpt}))
        return selected[:5]

    def observation(self, ref_id, current=False):
        task = self.journal.task_id if current and self.journal is not None else None
        if current and task is None:
            return None
        row = self.store.db.execute(
            """SELECT e.tool_name, m.content FROM codeagent.context_messages m
               JOIN codeagent.tool_executions e ON e.result_ref = m.ref_id
               JOIN codeagent.sessions s ON s.id = m.session_id
               WHERE s.workspace_id = %s AND s.actor_id = %s AND m.ref_id = %s AND m.content_state = 'stored'
                 AND e.tool_name IN ('run_command', 'read_file') AND (%s::uuid IS NULL OR m.task_id = %s)""",
            (*self.scope, ref_id, task, task),
        ).fetchone()
        if row is None:
            return None
        output = json.loads(row[1]["content"])
        if row[0] == "read_file":
            excerpt = safe_excerpt("\n".join(line["text"] for line in output.get("lines", [])[:4]))
        else:
            raw = output.get("stderr") or output.get("stdout") or output.get("error", "")
            excerpt = safe_excerpt(raw[-EXCERPT_CHARS:]) if not contains_secret(raw) else ""
        if excerpt:
            return {"kind": "observation", "ref_id": ref_id}, {"kind": row[0], "excerpt": excerpt,
                                                               "exit_code": output.get("exit_code")}
        return None

    def resolve(self, source):
        kind = source["kind"]
        if kind == "observation":
            return self.observation(source["ref_id"])
        if kind == "user":
            stored = self.archive(source["ref_id"])
            if stored is not None and stored[0] == "user":
                excerpt = safe_excerpt(stored[1].get("content"))
                if excerpt:
                    return source, {"kind": kind, "excerpt": excerpt}
        elif kind == "file":
            current = file_snapshot(self.workspace, source["path"], source["start_line"], source["end_line"])
            if current is not None:
                digest, lines = current
                excerpt = safe_excerpt("\n".join(lines))
                if excerpt:
                    descriptor = source if digest == source["sha256"] else {key: value for key, value in source.items() if key != "ref_id"}
                    return {**descriptor, "sha256": digest}, {**descriptor, "sha256": digest,
                            "version_changed": digest != source["sha256"], "excerpt": excerpt}
        elif kind == "execution":
            row = self.store.db.execute(
                """SELECT e.arguments FROM codeagent.tool_executions e JOIN codeagent.tasks t ON t.id = e.task_id
                   JOIN codeagent.sessions s ON s.id = t.session_id WHERE s.workspace_id = %s AND s.actor_id = %s
                   AND e.id = %s AND e.tool_name = 'run_command' AND e.approval_status = 'approved'
                   AND e.execution_status = 'succeeded' AND e.exit_code = 0 AND e.command_sha256 = %s AND e.result_ref = %s""",
                (*self.scope, source["execution_id"], source["sha256"], source["ref_id"]),
            ).fetchone()
            if row is not None:
                stored = self.archive(source["ref_id"])
                output = json.loads(stored[1]["content"]) if stored else {}
                command = safe_excerpt((row[0] or {}).get("command"))
                excerpt = safe_excerpt(output.get("stdout", "") or output.get("stderr", ""))
                if command or excerpt:
                    return source, {**source, "exit_code": 0, "command": command, "excerpt": excerpt}
        return None

    def changed_file(self, sources):
        for source in sources:
            if source["kind"] == "file":
                current = file_snapshot(self.workspace, source["path"], source["start_line"], source["end_line"])
                if current is None or current[0] != source["sha256"]:
                    return True
        return False

    def flag(self, name, reason, ref_id=None):
        detail = self.store.details([name]).get(name)
        if detail is None:
            return False
        if ref_id is not None:
            if not isinstance(ref_id, str) or self.observation(ref_id, current=True) is None:
                raise ValueError("Use a stored command or file result from this user turn")
        else:
            source = self.user_source()
            ref_id = source[0] if source else None
        return self.store.flag_review(name, reason, detail[0], ref_id)

    def dispatch(self, call, _workspace):
        try:
            args = json.loads(call.function.arguments)
        except json.JSONDecodeError:
            return {"error": "Invalid JSON arguments"}
        if not isinstance(args, dict) or not isinstance(args.get("name"), str):
            return {"error": "Expected a project memory name"}
        name = args["name"]
        if call.function.name == "flag_memory_review":
            if args.keys() - {"name", "reason", "ref_id"} or args.get("reason") not in ("contradiction", "user_correction"):
                return {"error": "Expected a contradiction or user correction"}
            try:
                if self.flag(name, args["reason"], args.get("ref_id")):
                    return {"status": "queued", "name": name}
            except ValueError as exc:
                return {"error": str(exc)}
            return {"status": "not_queued", "name": name}
        detail = self.store.details([name]).get(name)
        index = args.get("index", 0)
        if args.keys() - {"name", "index"} or detail is None or type(index) is not int or not 0 <= index < len(detail[2]):
            return {"error": "Evidence index is unavailable"}
        match = self.resolve(detail[2][index])
        return {"source": match[1]} if match is not None else {"error": "Source is unavailable in this workspace and actor scope"}
