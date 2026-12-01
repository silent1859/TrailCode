"""Session-owned background commands, modeled on PamuCode's worker and notification flow."""

from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryFile
from threading import Event, Lock, Thread
from time import monotonic

import s01_agent_loop as s01
from memory_store import contains_secret
from postgres_store import DatabaseError


OUTPUT_BYTES = 65_536
STOP_WAIT = 12
COMMAND_TOOL = deepcopy(s01.TOOLS[0])
COMMAND_PARAMETERS = COMMAND_TOOL["function"]["parameters"]
COMMAND_PARAMETERS["properties"]["run_in_background"] = {
    "type": "boolean", "default": False, "description": "Return a job ID while this approved command runs in the background",
}


def stop_process(proc, env):
    if proc.poll() is not None:
        return True
    if os.name == "nt":
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            stopped = subprocess.run(
                [str(taskkill), "/pid", str(proc.pid), "/t", "/f"], env=env, timeout=8,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if stopped.returncode == 0:
                proc.wait(timeout=2)
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
        # Still try to stop the owned shell. A failed tree kill is reported as unconfirmed.
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return False

    try:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=2)
        return True
    except ProcessLookupError:
        try:
            proc.wait(timeout=2)
            return True
        except subprocess.TimeoutExpired:
            return False
    except (OSError, subprocess.TimeoutExpired):
        return False


def capture(file):
    file.seek(0)
    data = file.read(OUTPUT_BYTES + 1)
    return data[:OUTPUT_BYTES].decode("utf-8", errors="replace").replace("\r\n", "\n"), len(data) > OUTPUT_BYTES


def run_background_process(command, workspace, cancel, timeout):
    if cancel.is_set():
        return {"status": "cancelled", "error": "Cancelled before launching the command"}
    from security_runtime import ExecutionPolicy, SecurityDenied

    try:
        ExecutionPolicy(workspace).check_command(command)
    except SecurityDenied as exc:
        return {"status": "permission_denied", "policy_denied": True, "executed": False, "error": str(exc)}
    argv, env = s01.command_invocation(command)
    job = None
    options = {} if os.name == "nt" else {"start_new_session": True}
    with TemporaryFile() as stdout, TemporaryFile() as stderr:
        if os.name == "nt":
            from windows_process_job import WindowsProcessJob

            job = WindowsProcessJob()
        launch = job.launch if job else subprocess.Popen
        try:
            proc = launch(argv, cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                          stdout=stdout, stderr=stderr, **options)
        except BaseException:
            if job:
                job.close()
            raise
        deadline = monotonic() + timeout
        stop_reason = None
        cleanup_confirmed = True
        try:
            while proc.poll() is None:
                remaining = deadline - monotonic()
                if cancel.is_set() or remaining <= 0:
                    stop_reason = "cancelled" if cancel.is_set() else "timed_out"
                    cleanup_confirmed = job.terminate() if job else stop_process(proc, env)
                    break
                cancel.wait(min(0.1, remaining))
        finally:
            if job:
                try:
                    # Also account for children left behind after the shell exits normally.
                    cleanup_confirmed = job.terminate() and cleanup_confirmed
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    cleanup_confirmed = False
                finally:
                    job.close()
            elif stop_reason is None and proc.poll() is None:
                cleanup_confirmed = stop_process(proc, env)
        out, out_truncated = capture(stdout)
        err, err_truncated = capture(stderr)
        status = stop_reason or ("succeeded" if proc.returncode == 0 else "failed")
        result = {"status": status, "exit_code": proc.returncode, "stdout": out, "stderr": err,
                  "cleanup_verified": cleanup_confirmed if os.name == "nt" else False,
                  "process_scope": "windows_job" if os.name == "nt" else "posix_group",
                  "stdout_truncated": out_truncated, "stderr_truncated": err_truncated}
        if not cleanup_confirmed:
            result.update(status="failed", cleanup_unconfirmed=True, error="Could not confirm process tree cleanup")
        elif status == "timed_out":
            result["error"] = f"Background command timed out after {timeout}s"
        elif status == "cancelled":
            result["error"] = "Background command was stopped"
        return result


@dataclass
class Job:
    job_id: str
    operation: object
    command: str
    cancel: Event = field(default_factory=Event)
    done: Event = field(default_factory=Event)
    result: dict | None = None


class BackgroundJobs:
    command_tool = COMMAND_TOOL

    def __init__(self, journal, dsn, *, limit=8, timeout=120):
        self.journal, self.dsn = journal, dsn
        self.limit, self.timeout = limit, timeout
        self.lock = Lock()
        self.jobs = {}
        self.ready = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        with self.lock:
            self.closed = True
        unfinished = self.stop("all")
        if any(status in {"running", "cleanup_unconfirmed"} for status in unfinished.values()):
            print("[Background] 退出时未能确认所有后台命令均已停止")

    def requested(self, call):
        if call.function.name != "run_command":
            return False
        try:
            args = json.loads(call.function.arguments)
        except json.JSONDecodeError:
            return False
        return isinstance(args, dict) and args.get("run_in_background") is True

    def is_full(self):
        with self.lock:
            return self.closed or sum(job.result is None for job in self.jobs.values()) >= self.limit

    def start(self, operation, call, workspace, post_tool):
        command = json.loads(call.function.arguments)["command"]
        with self.lock:
            job = Job(f"bg_{len(self.jobs) + 1:04d}", operation, command)
            self.journal.start_background(operation, job.job_id)
            self.jobs[job.job_id] = job

        def finish(result):
            result = {"event": "background_completed", "job_id": job.job_id, **result}
            if result["status"] == "succeeded":
                result["execution_id"] = f"exec_{operation.hex}"
            try:
                self.journal.finish_background(operation, result, self.dsn)
            except DatabaseError:
                result.pop("execution_id", None)
                result["audit_error"] = "Could not save the terminal state to PostgreSQL"
            with self.lock:
                job.result = result
                self.ready.append(job.job_id)
            job.done.set()
            post_tool(result)

        def worker():
            try:
                result = run_background_process(command, workspace, job.cancel, self.timeout)
            except Exception as exc:
                result = {"status": "failed", "error": f"Background command failed ({type(exc).__name__})"}
            finish(result)

        try:
            Thread(target=worker, name=job.job_id, daemon=True).start()
        except RuntimeError:
            finish({"status": "failed", "error": "Background worker did not start"})
        return {"status": "running", "job_id": job.job_id}

    def collect_messages(self):
        with self.lock:
            ready = [self.jobs[job_id] for job_id in self.ready]
            self.ready.clear()
        return [{"role": "user", "content": json.dumps(job.result, ensure_ascii=False),
                 "_background_operation": str(job.operation)} for job in ready]

    def stop(self, selector):
        with self.lock:
            jobs = list(self.jobs.values()) if selector == "all" else [self.jobs[selector]]
            for job in jobs:
                if job.result is None:
                    job.cancel.set()
        deadline = monotonic() + STOP_WAIT
        for job in jobs:
            job.done.wait(max(0, deadline - monotonic()))
        with self.lock:
            return {job.job_id: ("running" if job.result is None else
                                 "cleanup_unconfirmed" if job.result.get("cleanup_unconfirmed") else job.result["status"])
                    for job in jobs}

    def handle_command(self, query):
        parts = query.split()
        if not parts:
            return False
        if parts[0] == "/background":
            if len(parts) != 1:
                print("用法 /background")
                return True
            with self.lock:
                if not self.jobs:
                    print("[Background] 当前会话没有后台作业")
                for job in self.jobs.values():
                    status = "running" if job.result is None else job.result["status"]
                    label = "[命令含疑似凭据]" if contains_secret(job.command) else repr(job.command[:100])
                    print(f"  {job.job_id} {status} {label}")
            return True
        if parts[0] != "/stop":
            return False
        if len(parts) != 2:
            print("用法 /stop <bg_id> 或 /stop all")
            return True
        try:
            for job_id, status in self.stop(parts[1]).items():
                print(f"[Background] {job_id} {status}")
        except KeyError:
            print("[Background] 当前会话未找到该作业")
        return True
