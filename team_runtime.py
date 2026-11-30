"""Persistent, concurrent teammates for the Lead's explicitly queued tasks."""

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
from threading import Event, Lock, Thread
from time import monotonic
from uuid import UUID, uuid4

from memory_store import contains_secret
from postgres_store import DatabaseError, PostgresJournal, connect
import s02_tool_use as s02
import s03_permission as s03
from s06_subagent import run_subagent
from task_board import TASK_ID, TaskRuleError, decode_id, task_id, text, tool
from team_store import TeamStore


MAX_WORKERS = 4
APPROVAL_SECONDS = 120
WORKER_ID = {"type": "string", "description": "Registered teammate ID"}
TOOLS = (
    tool("spawn_teammate", "Start a background teammate that claims ready tasks from this session's team queue.", {
        "name": {"type": "string", "maxLength": 40},
    }, ("name",)),
    tool("queue_team_task", "Queue a task for a teammate. A writable task runs in its own Git worktree.", {
        "task_id": TASK_ID, "access": {"type": "string", "enum": ["read_only", "write"], "default": "read_only"},
    }, ("task_id",)),
    tool("list_teammates", "Show teammates and recent team assignments.", {}),
    tool("stop_teammate", "Ask a teammate to stop and release an unfinished task.", {"worker_id": WORKER_ID}, ("worker_id",)),
)
PARAMETERS = {spec["function"]["name"]: spec["function"]["parameters"] for spec in TOOLS}


@dataclass
class Worker:
    id: UUID
    name: str
    stop: Event = field(default_factory=Event)
    thread: Thread | None = None
    status: str = "idle"


@dataclass
class Approval:
    name: str
    ready: Event = field(default_factory=Event)
    approved: bool = False


def git_command(root, *args):
    from security_runtime import child_environment

    env = child_environment()
    try:
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=20, env=env).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise TaskRuleError(f"Git worktree operation failed ({type(exc).__name__})") from None


def worker_name(worker):
    return f"teammate_{worker.id.hex}"


class TeamRuntime:
    def __init__(self, journal, dsn, context_chars, *, auto_report=False):
        self.journal, self.dsn, self.context_chars = journal, dsn, context_chars
        self.store = TeamStore(journal)
        self.lock = Lock()
        self.git_lock = Lock()
        self.stop = Event()
        self.auto_report = auto_report
        self.results_ready = Event()
        self.workers = {}
        self.approvals = {}
        self.reports = {}

    @contextmanager
    def running(self, model, workspace, client_factory):
        self.model, self.workspace, self.client_factory = model, workspace, client_factory

        def heartbeat():
            last_cleanup = 0
            while not self.stop.wait(5):
                try:
                    with connect(self.dsn) as db:
                        with self.lock:
                            alive = [worker.id for worker in self.workers.values() if worker.thread.is_alive()]
                        store = TeamStore(self.journal, db)
                        store.renew(alive)
                        if getattr(self, "auto_clean", False) and monotonic() - last_cleanup >= 30:
                            self.cleanup_worktrees(db)
                            last_cleanup = monotonic()
                except DatabaseError:
                    print("[Teams] 暂时无法续期任务认领记录")

        keeper = Thread(target=heartbeat, name="team-heartbeat", daemon=True)
        keeper.start()
        try:
            yield
        finally:
            self.stop.set()
            with self.lock:
                workers = list(self.workers.values())
                for approval in self.approvals.values():
                    approval.ready.set()
            deadline = monotonic() + 22
            for worker in workers:
                worker.thread.join(max(0, deadline - monotonic()))
            if any(worker.thread.is_alive() for worker in workers):
                print("[Teams] 退出时仍有队友请求未收束，已通知停止")
            keeper.join(5)
            self.store.close()

    def spawn(self, name):
        name = text(name, "name", 40)
        with self.lock:
            active = [worker for worker in self.workers.values() if worker.status != "stopped"]
            if len(active) >= MAX_WORKERS or any(worker.name == name for worker in active):
                raise TaskRuleError(f"Use a unique name and at most {MAX_WORKERS} active teammates")
            worker = Worker(uuid4(), name)
            self.store.register(worker.id, name)
            worker.thread = Thread(target=self.work, args=(worker,), name=worker_name(worker), daemon=True)
            try:
                worker.thread.start()
            except RuntimeError:
                self.store.worker_status(worker.id, "stopped")
                raise TaskRuleError("Could not start teammate") from None
            self.workers[worker_name(worker)] = worker
        return {"worker_id": worker_name(worker), "name": name}

    def work(self, worker):
        def stopped():
            return self.stop.is_set() or worker.stop.is_set()

        try:
            with connect(self.dsn) as db:
                store = TeamStore(self.journal, db)
                try:
                    while not stopped():
                        assignment = store.next(worker.id)
                        if assignment is None:
                            worker.stop.wait(0.3)
                            continue
                        worker.status = "working"
                        self.run_assignment(store, worker, assignment, stopped)
                        worker.status = "idle"
                finally:
                    store.worker_status(worker.id, "stopped")
        except DatabaseError:
            print(f"[Teams] {worker.name} 因数据库连接失败停止")
        finally:
            worker.status = "stopped"

    def worktree(self, store, job):
        with self.git_lock:
            root = Path(git_command(self.workspace, "rev-parse", "--show-toplevel")).resolve()
            if root != self.workspace:
                raise TaskRuleError("Start the agent at the Git repository root to run writable team tasks")
            parent = root / ".codeagent" / "worktrees"
            if not parent.resolve().is_relative_to(root):
                raise TaskRuleError("Team worktree directory must remain inside the workspace")
            parent.mkdir(parents=True, exist_ok=True)
            path = parent / job.hex
            branch = f"codeagent/team/{job.hex}"
            store.track(job, path=str(path), branch=branch)
            git_command(root, "-c", f"core.hooksPath={path / '.hooks-disabled'}", "worktree", "add", "-b", branch, "--", str(path), "HEAD")
            return path

    def run_assignment(self, store, worker, assignment, stopped):
        from execution_runtime import RunControl, running

        control = RunControl(max_model_calls=16, timeout=180, cancel=worker.stop, stop_requested=stopped)
        factory = getattr(self, "run_scope", None)
        scope = factory(self, worker, assignment[0], control) if factory else nullcontext()
        try:
            with running(control), scope:
                self._run_assignment(store, worker, assignment, stopped, control)
        finally:
            store.execution_closed(assignment[0], worker.id, all(control.process_receipts))

    def _run_assignment(self, store, worker, assignment, stopped, control):
        from execution_runtime import BudgetExceeded, ModelResponseError, RunStopped
        from s01_agent_loop import ContextCapacityError

        job, access, item = assignment
        final_status, report = "failed", {"error": "Teammate execution did not complete"}
        try:
            workspace = self.worktree(store, job) if access == "write" else self.workspace
            if stopped():
                final_status, report = "cancelled", {"error": "Teammate stopped"}
                return
            journal = PostgresJournal(store.db, self.journal.workspace_id, self.journal.actor_id,
                                      retain_content=self.journal.retain_content, verification_receipts=True)
            journal.workspace = workspace
            prompt = (
                f"队友 {worker.name} 负责 {item['id']}：{item['subject']}\n{item['description']}\n"
                f"验证命令：{item['verification_command'] or '未指定'}\n"
                "最终只输出 JSON 对象，字段 status 为 done 或 incomplete，summary 为简短结果，含文件行号、实际验证和待办。"
            )

            @contextmanager
            def scope():
                with journal.session(self.model), journal.turn(prompt):
                    store.track(job, journal=journal)
                    yield journal

            with self.client_factory(20) as client:
                from file_checkpoints import FileCheckpoints

                control.checkpoints = FileCheckpoints(workspace, journal.session_id, control.run_id, journal)
                report = run_subagent(client, self.model, prompt, workspace, context_chars=self.context_chars,
                                      journal_scope=scope(), allowed_tools=s03.READ_ONLY_TOOLS if access == "read_only" else None,
                                      context_window=getattr(self, "context_window", None), output_tokens=getattr(self, "output_tokens", 4096),
                                      confirm=lambda *args, **kw: self.confirm(worker, stopped, *args, **kw), stop_requested=stopped)
            if stopped():
                final_status = "cancelled"
            elif "summary" in report:
                lines = report["summary"].strip().splitlines()
                if lines[:1] in (["```"], ["```json"]) and lines[-1:] == ["```"]:
                    lines = lines[1:-1]
                result = json.loads("\n".join(lines))
                if (not isinstance(result, dict) or result.get("status") not in ("done", "incomplete")
                        or not isinstance(result.get("summary"), str) or not result["summary"].strip()):
                    raise ValueError("Invalid teammate completion report")
                report["summary"] = result["summary"].strip()[:1200]
                if result["status"] == "done":
                    final_status = "review" if access == "write" else "completed"
        except (ValueError, OSError) as exc:
            report = {**report, "error": str(exc)[:240]}
        except RunStopped:
            final_status, report = "cancelled", {"error": "Teammate stopped; unfinished operations require reconciliation"}
        except (BudgetExceeded, ModelResponseError, ContextCapacityError) as exc:
            final_status, report = "review", {"error": str(exc)[:240]}
        finally:
            conflicts = store.record_checks(job)
            if conflicts:
                report["conflicts"] = [{"execution_a": str(a), "execution_b": str(b), "command_sha256": command}
                                       for a, b, command in conflicts]
                final_status = "review"
            content, state = self.journal.content(report)
            with self.lock:
                if state == "disabled":
                    self.reports[job] = report if not contains_secret(str(report)) else {"error": "Report contains suspected credentials"}
                try:
                    finished = store.finish(job, worker.id, item, final_status, content, state)
                except TaskRuleError as exc:
                    final_status = "review"
                    report["error"] = str(exc)
                    content, state = self.journal.content(report)
                    finished = store.finish(job, worker.id, item, final_status, content, state)
                if not finished:
                    self.reports.pop(job, None)
            control.outcome = "cancelled" if final_status == "cancelled" else (
                "completed" if finished and final_status == "completed" else "paused")
            control.event("team.report", status=final_status if finished else "lease_expired", report=report)
            if self.auto_report:
                self.results_ready.set()
            detail = (report.get("summary") or report.get("error") or "")[:240]
            if contains_secret(str(report)):
                detail = ""
            print(f"\n[Teams] {worker.name} {item['id']} {final_status if finished else 'lease_expired'} {detail}")

    def confirm(self, worker, stopped, name, args, workspace, *, target=None):
        from execution_runtime import CURRENT_RUN

        if stopped():
            return False
        control = CURRENT_RUN.get()
        if control and control.confirm:
            return control.confirm(name, args, workspace, target=target, worker=worker_name(worker))
        approval_id = f"approve_{uuid4().hex[:12]}"
        approval = Approval(worker.name)
        with self.lock:
            self.approvals[approval_id] = approval
        print(f"\n[Teams] {worker.name} 请求 {name}，目录 {workspace}，目标 {target or '-'}\n"
              f"  {args!r}\n  /team approve {approval_id} 或 /team deny {approval_id}")
        try:
            return approval.ready.wait(APPROVAL_SECONDS) and approval.approved and not stopped()
        finally:
            with self.lock:
                self.approvals.pop(approval_id, None)

    def stop_worker(self, worker_id):
        with self.lock:
            worker = self.workers.get(worker_id)
            if worker is None or worker.status == "stopped":
                raise TaskRuleError("Teammate is not active")
            worker.stop.set()
            for approval in self.approvals.values():
                if approval.name == worker.name:
                    approval.ready.set()
        return {"worker_id": worker_id, "status": "stopping"}

    def list_team(self):
        with self.lock:
            workers = [{"worker_id": worker_name(w), "name": w.name, "status": w.status} for w in self.workers.values()]
            approvals = list(self.approvals)
        jobs = [{"job_id": f"teamjob_{job.hex}", "task_id": task_id(ident), "access": access, "status": status,
                 "worker": name, "worktree": path, "branch": branch, "cleanup_status": cleanup,
                 "cleanup_reason": reason, "integration_commit": integration, "processes_verified": verified,
                 "execution_closed_at": closed.isoformat() if closed else None}
                for job, ident, access, status, name, path, branch, cleanup, reason, integration, verified, closed in self.store.list_jobs()]
        return {"workers": workers, "jobs": jobs, "pending_approvals": approvals}

    def dispatch(self, call, _workspace):
        name = call.function.name
        try:
            args = s02.parse_tool_arguments(call, PARAMETERS[name])
            if name == "spawn_teammate":
                return self.spawn(args["name"])
            if name == "queue_team_task":
                access = args.get("access", "read_only")
                if access not in ("read_only", "write"):
                    raise TaskRuleError("access must be read_only or write")
                job = self.store.queue(args["task_id"], access)
                return {"job_id": f"teamjob_{job.hex}", "task_id": args["task_id"], "status": "queued"}
            if name == "stop_teammate":
                return self.stop_worker(args["worker_id"])
            return self.list_team()
        except ValueError as exc:
            return {"error": str(exc)}

    def handle_command(self, query):
        from execution_runtime import report

        if getattr(self, "auto_clean", False):
            self.cleanup_worktrees()
        parts = query.split()
        if not parts or parts[0] != "/team":
            return False
        if len(parts) == 1:
            report(json.dumps(self.list_team(), ensure_ascii=False))
        elif len(parts) == 3 and parts[1] == "keep":
            ident = decode_id(parts[2], "teamjob_")
            self.store.db.execute("UPDATE codeagent.team_jobs SET cleanup_status = 'kept' WHERE id = %s AND lead_session_id = %s",
                                  (ident, self.journal.session_id))
            report("[Teams] 已登记保留目录")
        elif len(parts) == 4 and parts[1] == "integrated":
            ident = decode_id(parts[2], "teamjob_")
            commit = git_command(self.workspace, "rev-parse", "--verify", parts[3] + "^{commit}")
            self.store.db.execute("""UPDATE codeagent.team_jobs j SET integration_commit = %s
                                     FROM codeagent.work_items w WHERE j.id = %s AND j.lead_session_id = %s
                                       AND w.workspace_id = j.workspace_id AND w.id = j.work_item_id
                                       AND w.status = 'completed' AND j.status IN ('review', 'completed')""",
                                  (commit, ident, self.journal.session_id))
            report("[Teams] 已登记整合提交")
            if getattr(self, "auto_clean", False):
                self.cleanup_worktrees()
        elif len(parts) == 3 and parts[1] in ("approve", "deny"):
            with self.lock:
                approval = self.approvals.get(parts[2])
                if approval is None or approval.ready.is_set():
                    report("[Teams] 找不到待确认的操作")
                else:
                    approval.approved = parts[1] == "approve"
                    approval.ready.set()
                    report("[Teams] 已处理审批")
        elif len(parts) == 3 and parts[1] == "stop":
            try:
                report(self.stop_worker(parts[2]))
            except ValueError as exc:
                report(f"[Teams] {exc}")
        else:
            report("用法 /team、/team approve <ID>、/team deny <ID>、/team stop <ID>、/team keep <job> 或 /team integrated <job> <commit>")
        return True

    def cleanup_worktrees(self, db=None):
        from worktree_cleanup import cleanup_worktree

        db = self.store.db if db is None else db
        rows = db.execute("""SELECT j.id, j.worktree_path, j.integration_commit, j.processes_verified, j.execution_closed_at FROM codeagent.team_jobs j
                                       JOIN codeagent.work_items w ON w.workspace_id = j.workspace_id AND w.id = j.work_item_id
                                       WHERE j.lead_session_id = %s AND j.cleanup_status IN ('retained', 'cleaning')
                                         AND j.integration_commit IS NOT NULL AND w.status = 'completed'
                                         AND j.status IN ('review', 'completed')""", (self.journal.session_id,)).fetchall()
        for job, path, commit, verified, closed in rows:
            if not verified or closed is None:
                db.execute("UPDATE codeagent.team_jobs SET cleanup_reason = 'execution_not_verified' WHERE id = %s", (job,))
                continue
            key = "cleanup:" + str(job)
            with db.transaction():
                locked = db.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (key,)).fetchone()[0]
                if not locked:
                    continue
                claimed = db.execute("UPDATE codeagent.team_jobs SET cleanup_status = 'cleaning' WHERE id = %s AND cleanup_status IN ('retained', 'cleaning') RETURNING id",
                                     (job,)).fetchone()
                if not claimed:
                    continue
                try:
                    with self.git_lock:
                        result = cleanup_worktree(self.workspace, path, commit)
                except (OSError, ValueError, subprocess.SubprocessError):
                    result = {"status": "retained"}
                db.execute("UPDATE codeagent.team_jobs SET cleanup_status = %s, cleaned_at = CASE WHEN %s = 'cleaned' THEN now() ELSE NULL END, cleanup_reason = %s WHERE id = %s",
                           (result["status"], result["status"], result.get("reason", "cleanup_error"), job))

    def collect_messages(self):
        messages = []
        rows = self.store.pending_deliveries() if self.auto_report else self.store.deliveries()
        for job, ident, status, name, path, branch, context, stored in rows:
            with self.lock:
                report = self.reports.get(job, stored) if self.auto_report else self.reports.pop(job, stored)
            event = {"event": "team_result", "job_id": f"teamjob_{job.hex}", "task_id": task_id(ident),
                     "status": status, "worker": name, "worktree": path, "branch": branch,
                     "context_id": str(context) if context else None, "report": report}
            messages.append({"role": "user", "content": json.dumps(event, ensure_ascii=False), "_team_event": str(job)})
        return messages

    def acknowledge_messages(self, messages):
        jobs = [UUID(message["_team_event"]) for message in messages]
        self.store.acknowledge_deliveries(jobs)
        with self.lock:
            for job in jobs:
                self.reports.pop(job, None)
