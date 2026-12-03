"""Loopback HTTP control and durable SSE delivery for the integrated CLI runtime."""

import argparse
from contextlib import contextmanager
from copy import copy
from functools import wraps
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

from execution_runtime import BudgetExceeded, EVENT_WRITING, RunControl, RunStopped, running
from memory_store import contains_secret
from postgres_store import DatabaseError, PostgresJournal, connect
from redis_runtime import WakeupHub, configured_backend


TERMINAL = {"completed", "paused", "cancelled", "failed", "interrupted"}


def event_storage(function):
    @wraps(function)
    def quiet(*args, **kwargs):
        token = EVENT_WRITING.set(True)
        try:
            return function(*args, **kwargs)
        finally:
            EVENT_WRITING.reset(token)
    return quiet


class WebService:
    def __init__(self, dsn, workspace, organization, actor, options=None, executor=None):
        self.dsn, self.workspace = dsn, Path(workspace).resolve()
        self.options, self.executor = options, executor
        self.stop, self.lock = Event(), Lock()
        self.workers, self.controls = {}, {}
        with connect(dsn) as db:
            db.require_schema(13)
            self.workspace_id, self.actor = db.register_workspace(self.workspace, organization, actor)
        self.redis = configured_backend(["web", str(self.workspace_id), str(self.actor)])
        self.wakeup = WakeupHub(self.redis)
        self.cancellation_monitor = Thread(target=self.watch_cancellations, daemon=True, name="web-cancellation")
        self.cancellation_monitor.start()

    def watch_cancellations(self):
        while not self.stop.is_set():
            version = self.wakeup.stamp("cancellations")
            with self.lock:
                controls = dict(self.controls)
            if not controls:
                self.wakeup.wait("cancellations", version, 0.1, self.stop)
                continue
            try:
                with connect(self.dsn) as db:
                    rows = db.execute("SELECT id FROM codeagent.web_runs WHERE id = ANY(%s::uuid[]) AND cancel_requested",
                                      ([UUID(ident) for ident in controls],)).fetchall()
                for (ident,) in rows:
                    controls[str(ident)].cancel.set()
            except DatabaseError:
                # Execution still observes its time budget if storage is temporarily unavailable.
                pass
            self.wakeup.wait("cancellations", version, self.wakeup.interval(0.1), self.stop)

    @contextmanager
    def team_scope(self, team, worker, job, control):
        identifier = uuid4()
        with connect(self.dsn) as db:
            db.execute("""INSERT INTO codeagent.web_runs
                          (id, session_id, request_id, request_hash, message, status, kind, team_job_id)
                          VALUES (%s, %s, %s, %s, %s, 'running', 'team', %s)""",
                       (identifier, team.journal.session_id, "team:" + job.hex, job.hex,
                        "队友 " + worker.name, job))
        control.confirm = lambda *args, **kwargs: self.confirm(identifier, control, *args, **kwargs)
        control.sink = lambda event: self.emit(identifier, event)
        with self.lock:
            self.controls[str(identifier)] = control
        try:
            control.event("run.started", worker=worker.name, team_job_id=str(job))
            yield
        finally:
            try:
                self.emit(identifier, {"kind": "run.finished", "status": control.outcome})
                with connect(self.dsn) as db:
                    db.execute("UPDATE codeagent.web_approvals SET status = 'cancelled' WHERE run_id = %s AND status = 'pending'", (identifier,))
            finally:
                with self.lock:
                    self.controls.pop(str(identifier), None)

    def create_session(self):
        with connect(self.dsn) as db:
            journal = PostgresJournal(db, self.workspace_id, self.actor, retain_content=True)
            with journal.session(os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")):
                return str(journal.session_id)

    def session(self, db, session_id):
        identifier = UUID(str(session_id))
        row = db.execute("SELECT id FROM codeagent.sessions WHERE id = %s AND workspace_id = %s AND actor_id = %s",
                         (identifier, self.workspace_id, self.actor)).fetchone()
        if row is None:
            raise ValueError("Session not found")
        return identifier

    def run(self, db, run_id):
        row = db.execute("""SELECT r.id, r.session_id, r.status, r.event_seq FROM codeagent.web_runs r
                            JOIN codeagent.sessions s ON s.id = r.session_id
                            WHERE r.id = %s AND s.workspace_id = %s AND s.actor_id = %s""",
                         (UUID(str(run_id)), self.workspace_id, self.actor)).fetchone()
        if row is None:
            raise ValueError("Run not found")
        return row

    def submit(self, session_id, request_id, message):
        if not isinstance(message, str) or not message.strip() or len(message) > 16000 or contains_secret(message):
            raise ValueError("Invalid message or suspected credentials")
        if message.strip() == "/exit":
            raise ValueError("/exit is a CLI command; close the page to disconnect")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ValueError("A stable request_id is required")
        hashed = sha256(message.encode("utf-8")).hexdigest()
        with connect(self.dsn) as db, db.transaction():
            session = self.session(db, session_id)
            db.execute("""INSERT INTO codeagent.web_runs(id, session_id, request_id, request_hash, message)
                          VALUES (%s, %s, %s, %s, %s) ON CONFLICT(session_id, request_id) DO NOTHING""",
                       (uuid4(), session, request_id, hashed, message))
            run_id, previous, status = db.execute("SELECT id, request_hash, status FROM codeagent.web_runs WHERE session_id = %s AND request_id = %s",
                                                 (session, request_id)).fetchone()
            if previous != hashed:
                raise ValueError("request_id was already used for different content")
        self.wakeup.notify("session:" + str(session))
        self.start(session)
        return {"run_id": str(run_id), "status": status}

    @event_storage
    def emit(self, run_id, event):
        payload = event if not contains_secret(json.dumps(event, ensure_ascii=False)) else {"kind": event["kind"], "redacted": True}
        with connect(self.dsn) as db, db.transaction():
            seq = db.execute("UPDATE codeagent.web_runs SET event_seq = event_seq + 1 WHERE id = %s RETURNING event_seq",
                             (run_id,)).fetchone()[0]
            db.execute("INSERT INTO codeagent.web_events(run_id, seq, data) VALUES (%s, %s, %s)", (run_id, seq, db.jsonb(payload)))
            status = {"run.finished": event.get("status", "completed"), "run.paused": "paused", "run.cancelled": "cancelled"}.get(event["kind"])
            if status:
                db.execute("UPDATE codeagent.web_runs SET status = %s WHERE id = %s", (status, run_id))
        self.wakeup.notify("run:" + str(run_id))

    def snapshot_events(self, db, run_id, high):
        # Authorization and current watermark are always read from PostgreSQL first.
        identity = [str(run_id), high]
        cached = self.redis.get_json("event-snapshot", identity) if self.redis else None
        if (isinstance(cached, list) and len(cached) == high
                and all(isinstance(row, dict) and type(row.get("seq")) is int
                        and row["seq"] == index and isinstance(row.get("data"), dict)
                        for index, row in enumerate(cached, 1))):
            return cached
        rows = db.execute("SELECT seq, data FROM codeagent.web_events WHERE run_id = %s AND seq <= %s ORDER BY seq",
                          (run_id, high)).fetchall()
        events = [{"seq": number, "data": data} for number, data in rows]
        if self.redis:
            self.redis.set_json("event-snapshot", identity, events, ttl=60)
        return events

    def snapshot(self, session_id):
        with connect(self.dsn) as db, db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            session = self.session(db, session_id)
            history = db.execute("""SELECT m.ref_id, m.seq, m.content FROM codeagent.context_messages m
                                    JOIN codeagent.agent_contexts c ON c.id = m.context_id
                                    WHERE c.session_id = %s ORDER BY m.seq""", (session,)).fetchall()
            runs = db.execute("SELECT id, status, event_seq, kind FROM codeagent.web_runs WHERE session_id = %s ORDER BY created_at, id",
                              (session,)).fetchall()
            run_states = []
            for ident, status, seq, kind in runs:
                events = self.snapshot_events(db, ident, seq)
                approvals = db.execute("SELECT id, tool, arguments FROM codeagent.web_approvals WHERE run_id = %s AND status = 'pending' ORDER BY created_at, id", (ident,)).fetchall()
                run_states.append({"run_id": str(ident), "status": status, "cursor": seq, "kind": kind,
                                   "pending_approvals": [{"approval_id": str(a), "tool": tool, "arguments": arguments} for a, tool, arguments in approvals],
                                   "events": events})
            return {"session_id": str(session), "messages": [{"ref_id": ref, "seq": seq, "message": message} for ref, seq, message in history],
                    "runs": run_states}

    def cancel(self, run_id):
        with connect(self.dsn) as db:
            row = self.run(db, run_id)
            db.execute("UPDATE codeagent.web_runs SET cancel_requested = true, status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END WHERE id = %s",
                       (row[0],))
            db.execute("UPDATE codeagent.web_approvals SET status = 'cancelled' WHERE run_id = %s AND status = 'pending'", (row[0],))
        with self.lock:
            control = self.controls.get(str(run_id))
            if control:
                control.cancel.set()
        self.wakeup.notify("cancellations")
        self.wakeup.notify("run:" + str(run_id))
        return {"cancel_requested": True}

    def approve(self, run_id, approval_id, approved):
        if type(approved) is not bool:
            raise ValueError("approved must be boolean")
        with connect(self.dsn) as db:
            run = self.run(db, run_id)
            row = db.execute("""UPDATE codeagent.web_approvals SET status = %s WHERE id = %s AND run_id = %s
                                AND status = 'pending' AND EXISTS(SELECT 1 FROM codeagent.web_runs WHERE id = %s AND status = 'running' AND NOT cancel_requested)
                                RETURNING id""", ("approved" if approved else "denied", UUID(approval_id), run[0], run[0])).fetchone()
            if row is None:
                raise ValueError("Approval is no longer pending")
        self.wakeup.notify("run:" + str(run_id))
        return {"accepted": True}

    def confirm(self, run_id, control, tool, arguments, workspace, **details):
        if contains_secret(json.dumps(arguments)):
            return False
        identifier = uuid4()
        with connect(self.dsn) as db:
            db.execute("INSERT INTO codeagent.web_approvals(id, run_id, tool, arguments) VALUES (%s, %s, %s, %s)",
                       (identifier, run_id, tool, db.jsonb(arguments)))
        self.emit(run_id, {"kind": "approval.requested", "approval_id": str(identifier), "tool": tool,
                           "arguments": arguments, "workspace": str(workspace),
                           "target": str(details.get("target") or ""), "worker": details.get("worker")})
        try:
            while not self.stop.is_set():
                version = self.wakeup.stamp("run:" + str(run_id))
                control.check()
                with connect(self.dsn) as db:
                    state = db.execute("SELECT status FROM codeagent.web_approvals WHERE id = %s", (identifier,)).fetchone()[0]
                if state != "pending":
                    self.emit(run_id, {"kind": "approval.resolved", "approval_id": str(identifier), "status": state})
                    return state == "approved"
                self.wakeup.wait("run:" + str(run_id), version,
                                 min(self.wakeup.interval(0.1), max(0, control.remaining())), control.cancel)
            raise RunStopped("服务停止")
        finally:
            with connect(self.dsn) as db:
                db.execute("UPDATE codeagent.web_approvals SET status = 'cancelled' WHERE id = %s AND status = 'pending'", (identifier,))

    def start(self, session):
        with self.lock:
            previous = self.workers.get(str(session))
            if previous and previous.is_alive():
                return
            worker = Thread(target=self.execute_session, args=(session,), daemon=True, name=f"web-{session}")
            self.workers[str(session)] = worker
            worker.start()

    def execute_session(self, session):
        current = None
        try:
            with connect(self.dsn) as owner:
                if not owner.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", ("web:" + str(session),)).fetchone()[0]:
                    return
                stale = owner.execute("UPDATE codeagent.web_runs SET status = 'interrupted' WHERE session_id = %s AND status = 'running' RETURNING id",
                                      (session,)).fetchall()
                for row in stale:
                    owner.execute("UPDATE codeagent.web_approvals SET status = 'cancelled' WHERE run_id = %s AND status = 'pending'", (row[0],))
                    self.emit(row[0], {"kind": "run.interrupted", "reason": "执行者重新连接，请明确继续"})

                def read_message(_prompt):
                    nonlocal current
                    if current is not None:
                        # Covers slash commands or failures that returned before creating a turn control.
                        owner.execute("UPDATE codeagent.web_runs SET status = 'paused' WHERE id = %s AND status = 'running'", (current,))
                        with self.lock:
                            self.controls.pop(str(current), None)
                    while not self.stop.is_set():
                        version = self.wakeup.stamp("session:" + str(session))
                        with owner.transaction():
                            row = owner.execute("SELECT id, message, GREATEST(0, EXTRACT(EPOCH FROM (clock_timestamp() - created_at)) * 1000) FROM codeagent.web_runs WHERE session_id = %s AND status = 'queued' AND kind = 'foreground' ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED",
                                                (session,)).fetchone()
                            if row:
                                owner.execute("UPDATE codeagent.web_runs SET status = 'running' WHERE id = %s", (row[0],))
                        if row:
                            current = row[0]
                            self.emit(current, {"kind": "queue.finished", "duration_ms": float(row[2])})
                            if self.executor:
                                self.executor(current, row[1], self)
                                continue
                            return row[1]
                        self.wakeup.wait("session:" + str(session), version, self.wakeup.interval(0.1), self.stop)
                    raise EOFError

                def control_factory(control):
                    run_id = current
                    control.confirm = lambda *a, **kw: self.confirm(run_id, control, *a, **kw)
                    control.emit_text = None
                    control.web_run_id = current
                    with self.lock:
                        self.controls[str(current)] = control
                    return control

                @contextmanager
                def command_scope():
                    control = control_factory(RunControl(timeout=self.options.timeout))
                    control.sink = lambda event: self.emit(control.web_run_id, event)
                    control.outcome = "completed"
                    try:
                        with running(control):
                            control.event("run.started", command=True)
                            yield control
                    except RunStopped:
                        control.outcome = "cancelled"
                        self.emit(current, {"kind": "run.cancelled"})
                    except (ValueError, OSError, BudgetExceeded) as exc:
                        control.outcome = "paused"
                        self.emit(current, {"kind": "run.paused", "reason": str(exc)[:500]})
                    else:
                        if control.outcome != "delegated":
                            self.emit(current, {"kind": "run.finished", "status": "completed"})
                    finally:
                        with self.lock:
                            if self.controls.get(str(current)) is control:
                                self.controls.pop(str(current), None)

                if self.executor:
                    read_message("")
                else:
                    from trailcode import integrated

                    args = copy(self.options)
                    args.workspace = self.workspace
                    args.resume, args.postgres, args.db_save_content = str(session), True, True
                    args.input_reader, args.control_factory = read_message, control_factory
                    args.command_scope = command_scope
                    args.team_run_scope = self.team_scope
                    args.web_event_sink = lambda control, event: self.emit(control.web_run_id, event)
                    integrated(args)
        except EOFError:
            pass
        except Exception as exc:
            if current:
                self.emit(current, {"kind": "run.finished", "status": "failed", "error_type": type(exc).__name__})

    def close(self):
        self.stop.set()
        self.wakeup.close()
        with self.lock:
            for control in self.controls.values():
                control.cancel.set()
            workers = list(self.workers.values())
        for worker in workers:
            worker.join(2)
        self.cancellation_monitor.join(2)


def handler_for(service):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, status, value):
            data = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            try:
                origin = self.headers.get("Origin")
                if origin and origin != "http://" + self.headers.get("Host", ""):
                    return self.respond(403, {"error": "Origin not allowed"})
                if self.headers.get_content_type() != "application/json":
                    return self.respond(415, {"error": "application/json required"})
                length = int(self.headers.get("Content-Length", 0))
                if not 0 <= length <= 65536:
                    return self.respond(413, {"error": "Request too large"})
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("Expected a JSON object")
                path = urlparse(self.path).path.strip("/").split("/")
                if path == ["sessions"]:
                    value = {"session_id": service.create_session()}
                elif len(path) == 3 and path[0] == "sessions" and path[2] == "messages":
                    value = service.submit(path[1], body.get("request_id"), body.get("message"))
                elif len(path) == 3 and path[0] == "runs" and path[2] == "cancel":
                    value = service.cancel(path[1])
                elif len(path) == 4 and path[0] == "runs" and path[2] == "approvals":
                    value = service.approve(path[1], path[3], body.get("approved"))
                else:
                    return self.respond(404, {"error": "Unknown endpoint"})
                self.respond(200, value)
            except (ValueError, KeyError, TypeError):
                self.respond(400, {"error": "Invalid request, missing resource or conflicting request_id"})
            except DatabaseError:
                self.respond(503, {"error": "Storage unavailable"})

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path.strip("/").split("/")
            streaming = False
            try:
                if path == [""]:
                    page = Path(__file__).with_name("web").joinpath("index.html").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    self.wfile.write(page)
                    return
                if len(path) == 2 and path[0] == "sessions":
                    return self.respond(200, service.snapshot(path[1]))
                if len(path) != 3 or path[0] != "runs" or path[2] != "events":
                    return self.respond(404, {"error": "Unknown endpoint"})
                after = max(int(parse_qs(parsed.query).get("after", ["0"])[0]), int(self.headers.get("Last-Event-ID", "0")))
                with connect(service.dsn) as db:
                    run = service.run(db, path[1])
                if after < 0 or after > run[3]:
                    raise ValueError("Invalid event cursor")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                streaming = True
                while not service.stop.is_set():
                    version = service.wakeup.stamp("run:" + str(run[0]))
                    with connect(service.dsn) as db:
                        rows = db.execute("SELECT seq, data FROM codeagent.web_events WHERE run_id = %s AND seq > %s ORDER BY seq LIMIT 200", (run[0], after)).fetchall()
                        state, high = db.execute("SELECT status, event_seq FROM codeagent.web_runs WHERE id = %s", (run[0],)).fetchone()
                    for seq, data in rows:
                        self.wfile.write(f"id: {seq}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8"))
                        after = seq
                    self.wfile.flush()
                    if state in TERMINAL and after >= high:
                        return
                    if not rows:
                        self.wfile.write(b": waiting\n\n")
                        self.wfile.flush()
                        service.wakeup.wait("run:" + str(run[0]), version, service.wakeup.interval(0.5), service.stop)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except (ValueError, DatabaseError):
                if not streaming:
                    self.respond(400, {"error": "Invalid resource or storage unavailable"})
    return Handler


def main(argv=None):
    import s08_context_compact as context

    parser = context.make_parser("TrailCode local HTTP + SSE")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if min(args.max_model_calls, args.max_tool_calls, args.timeout, args.max_goal_blocks, args.output_tokens) <= 0 or (args.context_chars is not None and args.context_chars <= 0):
        parser.error("Execution budgets must be positive")
    from context_budget import ContextBudget, DEFAULT_CONTEXT_WINDOW

    try:
        ContextBudget(args.context_window if args.context_window is not None else DEFAULT_CONTEXT_WINDOW, args.output_tokens)
    except ValueError as error:
        parser.error(str(error))
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if not os.environ.get("DEEPSEEK_API_KEY"):
        parser.error("请先设置 DEEPSEEK_API_KEY 环境变量")
    args.db_check = args.db_init = False
    args.workspace_id = None
    args.goal_enabled = True
    with connect(os.environ.get("CODEAGENT_DATABASE_URL")) as db:
        db.require_schema(13)
    service = WebService(os.environ["CODEAGENT_DATABASE_URL"], args.workspace, os.environ.get("CODEAGENT_ORG_ID"),
                         os.environ.get("CODEAGENT_ACTOR_ID"), args)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(service))
    print(f"TrailCode HTTP + SSE http://127.0.0.1:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        service.close()
        server.server_close()
