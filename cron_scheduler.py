"""Queue due prompts and deliver them while the interactive agent is idle."""

from contextlib import contextmanager
from datetime import datetime
from threading import Event, Lock, Thread
from types import SimpleNamespace
from uuid import UUID, uuid4

from cron_store import CronStore, parse_cron
from memory_store import contains_secret
from postgres_store import DatabaseError, PostgresJournal, connect
from s01_agent_loop import agent_loop
import s02_tool_use as s02
import s03_permission as s03
import s04_hooks as s04
from s08_context_compact import ContextManager


def tool(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required,
                           "additionalProperties": False}}}


MAX_PROMPT_CHARS = 2_000
TOOLS = (
    tool("schedule_cron", "Schedule a prompt in the CLI host's local time. Recurring or durable jobs require approval.", {
        "cron": {"type": "string", "maxLength": 120, "description": "Five fields: minute hour day-of-month month weekday"},
        "prompt": {"type": "string", "maxLength": MAX_PROMPT_CHARS},
        "recurring": {"type": "boolean", "default": False, "description": "Repeat for up to seven days"},
        "durable": {"type": "boolean", "default": False, "description": "Restore the job in later CLI sessions"},
    }, ["cron", "prompt"]),
    tool("list_crons", "List active cron jobs and pending runs for the current workspace and actor.", {}, []),
    tool("cancel_cron", "Cancel future triggers and queued runs for a cron job.", {
        "job_id": {"type": "string"},
    }, ["job_id"]),
)
PARAMETERS = {entry["function"]["name"]: entry["function"]["parameters"] for entry in TOOLS}
SCHEDULED_TOOLS = [entry for entry in s02.TOOLS if entry["function"]["name"] in s03.READ_ONLY_TOOLS]


def schedule_args(call):
    args = s02.parse_tool_arguments(call, PARAMETERS["schedule_cron"])
    parse_cron(args["cron"])
    args["cron"] = " ".join(args["cron"].split())
    prompt = args["prompt"]
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_CHARS or "\x00" in prompt:
        raise ValueError(f"Prompt must contain 1–{MAX_PROMPT_CHARS} characters")
    for name in ("recurring", "durable"):
        if type(args.setdefault(name, False)) is not bool:
            raise ValueError(f"'{name}' must be a boolean")
    if args["durable"] and contains_secret(prompt):
        raise ValueError("Durable schedule prompts cannot contain suspected credentials")
    args["prompt"] = prompt.strip()
    return args


def cron_id(job_id):
    if not isinstance(job_id, str) or not job_id.startswith("cron_"):
        raise ValueError("Expected a cron job ID")
    try:
        return UUID(job_id[5:])
    except ValueError:
        raise ValueError("Expected a cron job ID") from None


def scheduled_permission(call, _workspace):
    if call.function.name not in s03.READ_ONLY_TOOLS:
        return {"status": "permission_denied", "policy_denied": True,
                "error": "Scheduled runs can use only glob and read_file"}
    return None


class CronScheduler:
    def __init__(self, journal, dsn, max_chars, *, clock=lambda: datetime.now().astimezone()):
        self.journal, self.dsn, self.max_chars = journal, dsn, max_chars
        self.clock = clock
        self.scope = (journal.workspace_id, journal.actor_id, journal.session_id)
        self.store = CronStore(journal.db, *self.scope)
        self.agent_lock = Lock()
        self.stop = Event()
        # Accessed only by the interactive or delivery loop while holding agent_lock.
        self.session_prompts = {}

    def approval_required(self, call):
        if call.function.name != "schedule_cron":
            return False
        try:
            args = schedule_args(call)
        except ValueError:
            return False
        return args["recurring"] or args["durable"]

    def check_permission(self, call, _workspace):
        try:
            args = schedule_args(call)
        except ValueError as exc:
            return {"error": str(exc)}
        if not (args["recurring"] or args["durable"]):
            return None
        print(f"\n[定时] 申请创建 {args['cron']}  周期={args['recurring']}  持久={args['durable']}")
        prompt = args["prompt"]
        print("  任务 " + ("[内容含疑似凭据]" if contains_secret(prompt) else repr(prompt)))
        try:
            approved = input("允许创建这项定时任务？ [y/N] ").strip().lower() in {"y", "yes"}
        except EOFError:
            approved = False
        if not approved:
            return {"status": "permission_denied", "error": "User declined the scheduled task"}
        return None

    def list_jobs(self):
        results = []
        for job_id, cron, prompt, recurring, expires, status, latest in self.store.list():
            durable = prompt is not None
            text = prompt if durable else self.session_prompts.get(job_id, "")
            results.append({"job_id": f"cron_{job_id.hex}", "cron": cron, "recurring": recurring,
                            "durable": durable, "status": status, "latest_run": latest,
                            "prompt": "[内容含疑似凭据]" if contains_secret(text) else text[:120],
                            "expires_at": expires.astimezone().isoformat() if expires else None})
        return results

    def cancel(self, identifier):
        job_id = cron_id(identifier)
        running = self.store.cancel(job_id)
        if running is None:
            return {"error": "No active or queued cron job with that ID"}
        self.session_prompts.pop(job_id, None)
        return {"status": "cancelled", "job_id": identifier, "running_run_preserved": running}

    def dispatch(self, call, _workspace):
        name = call.function.name
        try:
            if name == "schedule_cron":
                args = schedule_args(call)
                job_id = uuid4()
                expires = self.store.create(job_id, args["cron"], args["prompt"], args["recurring"], args["durable"],
                                            self.clock())
                if not args["durable"]:
                    self.session_prompts[job_id] = args["prompt"]
                return {"status": "scheduled", "job_id": f"cron_{job_id.hex}", "cron": args["cron"],
                        "durable": args["durable"], "recurring": args["recurring"],
                        "expires_at": expires.astimezone().isoformat() if expires else None}
            args = s02.parse_tool_arguments(call, PARAMETERS[name])
            return {"jobs": self.list_jobs()} if name == "list_crons" else self.cancel(args["job_id"])
        except ValueError as exc:
            return {"error": str(exc)}

    def handle_command(self, query):
        parts = query.split()
        if not parts or parts[0] != "/cron":
            return False
        if len(parts) == 1:
            jobs = self.list_jobs()
            if not jobs:
                print("[定时] 当前没有待执行的任务")
            for job in jobs:
                print(f"  {job['job_id']} {job['cron']} {job['latest_run'] or job['status']} {job['prompt']!r}")
        elif len(parts) == 3 and parts[1] == "cancel":
            identifiers = [job["job_id"] for job in self.list_jobs()] if parts[2] == "all" else [parts[2]]
            for job_id in identifiers:
                try:
                    result = self.cancel(job_id)
                    print(f"[定时] {job_id} {result.get('error', '已取消')}")
                except ValueError as exc:
                    print(f"[定时] {exc}")
        else:
            print("用法 /cron 或 /cron cancel <cron_id|all>")
        return True

    def poll(self, interval, work):
        while not self.stop.is_set():
            try:
                with connect(self.dsn) as db:
                    store = CronStore(db, *self.scope)
                    while not self.stop.wait(interval):
                        work(store)
            except DatabaseError:
                if not self.stop.wait(2):
                    print("[定时] PostgreSQL 暂不可用，将重新连接")

    def deliver(self, store, client_factory, model, workspace):
        if not self.agent_lock.acquire(blocking=False):
            return
        try:
            if self.stop.is_set():
                return
            run = store.claim()
            if run is None:
                return
            self.run_agent(store, run, client_factory, model, workspace)
        finally:
            self.agent_lock.release()

    def run_agent(self, store, run, client_factory, model, workspace):
        status = "failed"
        prompt = run.prompt if run.prompt is not None else self.session_prompts.get(run.job_id)
        try:
            if not prompt or self.stop.is_set():
                status = "cancelled"
                return
            journal = PostgresJournal(store.db, *self.scope[:2], retain_content=self.journal.retain_content)
            context = ContextManager(self.max_chars, context_window=getattr(self, "context_window", None),
                                     output_tokens=getattr(self, "output_tokens", 4096), journal=journal)
            journal.record_history = context.index
            hooks = s04.create_hooks(permission_hook=scheduled_permission)
            todo = SimpleNamespace(todos=[])
            denied = False

            def execute_tool(call, root):
                nonlocal denied
                result = s04.execute_tool(hooks, call, root, journal=journal)
                denied = denied or result.get("status") == "permission_denied"
                return result

            messages = [{"role": "system", "content": (
                f"你正在执行工作区 {workspace} 的一项定时任务。用 glob、grep 和 read_file 查看工作区。"
                "依据工具证据给出简报，说明无法完成的步骤，遇到需要交互审批的操作应停止该步骤。"
            )}, {"role": "user", "content": prompt}]
            print(f"\n[定时] cron_{run.job_id.hex} 开始执行")
            with client_factory(20) as client, journal.session(model), journal.turn(prompt):
                store.attach_task(run.id, journal.task_id)
                journal.record_history(messages)
                answer = agent_loop(
                    client, model, messages, workspace, tools=SCHEDULED_TOOLS, journal=journal,
                    tool_executor=execute_tool,
                    prepare_request=context.request_builder(todo),
                    stop_requested=self.stop.is_set,
                )
                if journal.responded and not denied:
                    status = "succeeded"
                elif self.stop.is_set():
                    status = "cancelled"
            print(f"[定时] cron_{run.job_id.hex} {status} > {answer}")
        except DatabaseError:
            raise
        except Exception as exc:
            print(f"[定时] cron_{run.job_id.hex} 执行失败 ({type(exc).__name__})")
        finally:
            store.finish(run.id, status)
            if run.prompt is None and not run.recurring:
                self.session_prompts.pop(run.job_id, None)

    @contextmanager
    def running(self, model, workspace, client_factory):
        def scan(store):
            store.enqueue(self.clock())

        def consume(store):
            self.deliver(store, client_factory, model, workspace)

        threads = [Thread(target=self.poll, args=(interval, callback), name=name, daemon=True)
                   for interval, callback, name in ((1, scan, "cron-scheduler"), (0.25, consume, "cron-delivery"))]
        started = []
        try:
            for thread in threads:
                thread.start()
                started.append(thread)
            yield
        finally:
            self.stop.set()
            for thread in started:
                thread.join(23)
            if any(thread.is_alive() for thread in started):
                print("[定时] 退出时仍有请求未收束")
            self.store.close_session()
