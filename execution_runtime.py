"""Per-turn cancellation, budgets, tracing and model response assembly."""

from contextlib import contextmanager, nullcontext
from functools import wraps
from contextvars import ContextVar
from contextvars import copy_context
from dataclasses import dataclass, field
import json
from threading import Event, Lock, Thread
from queue import Queue, Empty
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4


CURRENT_RUN = ContextVar("trailcode_run", default=None)
EVENT_WRITING = ContextVar("trailcode_event_writing", default=False)
MODEL_REQUEST_LIMIT = ContextVar("trailcode_model_request_limit", default=None)


class RunStopped(KeyboardInterrupt):
    pass


class ApprovalCancelled(RunStopped):
    result = {"status": "not_executed", "error": "用户取消审批，操作未执行"}


class BudgetExceeded(RuntimeError):
    pass


class ModelResponseError(RuntimeError):
    pass


@contextmanager
def model_request_budget(limit):
    quota = {"limit": limit, "used": 0}
    token = MODEL_REQUEST_LIMIT.set(quota)
    try:
        yield quota
    finally:
        MODEL_REQUEST_LIMIT.reset(token)


@dataclass
class RunControl:
    max_model_calls: int = 50
    max_tool_calls: int = 200
    timeout: float = 300
    run_id: str = field(default_factory=lambda: uuid4().hex)
    cancel: Event = field(default_factory=Event)
    sink: object = None
    emit_text: object = None
    confirm: object = None
    checkpoints: object = None
    operation: object = None
    model_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    started: float = field(default_factory=monotonic)
    lock: Lock = field(default_factory=Lock)
    events: list = field(default_factory=list)
    outcome: str = "paused"
    process_receipts: list = field(default_factory=list)
    stop_requested: object = None

    def remaining(self):
        return max(0.0, self.timeout - (monotonic() - self.started))

    def check(self):
        if self.stop_requested is not None and self.stop_requested():
            self.cancel.set()
        if self.cancel.is_set():
            raise RunStopped("本轮已取消")
        if self.remaining() <= 0:
            raise BudgetExceeded("本轮执行时间已达到上限")

    def reserve(self, kind):
        with self.lock:
            self.check()
            name = f"{kind}_calls"
            if getattr(self, name) >= getattr(self, f"max_{name}"):
                raise BudgetExceeded(f"本轮 {kind} 调用已达到上限")
            setattr(self, name, getattr(self, name) + 1)

    def event(self, kind, **data):
        with self.lock:
            entry = {"run_id": self.run_id, "kind": kind,
                     "elapsed_ms": round((monotonic() - self.started) * 1000, 3), **data}
            if self.sink is not None:
                token = EVENT_WRITING.set(True)
                try:
                    self.sink(entry)
                finally:
                    EVENT_WRITING.reset(token)
            self.events.append(entry)

    @contextmanager
    def span(self, kind, **data):
        start = monotonic()
        self.event(f"{kind}.started", **data)
        try:
            yield
        finally:
            self.event(f"{kind}.finished", duration_ms=(monotonic() - start) * 1000, **data)


@contextmanager
def running(control):
    token = CURRENT_RUN.set(control)
    try:
        yield control
    finally:
        CURRENT_RUN.reset(token)


def report(value):
    """Show a command result in the CLI and the active Web event stream."""
    text = str(value)
    print(text)
    control = CURRENT_RUN.get()
    if control:
        control.event("notice", text=text)


def traced(kind):
    def decorate(function):
        @wraps(function)
        def invoke(*args, **kwargs):
            control = CURRENT_RUN.get()
            with (control.span(kind) if control else nullcontext()):
                return function(*args, **kwargs)
        return invoke
    return decorate


def field_value(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def model_request(client, *, purpose="agent", stream=False, **request):
    from security_runtime import secure_messages

    control = CURRENT_RUN.get()
    request["messages"] = secure_messages(protocol_messages(request["messages"]))
    for attempt in range(2):
        quota = MODEL_REQUEST_LIMIT.get()
        if quota is not None:
            if quota["used"] >= quota["limit"]:
                raise BudgetExceeded("单次压缩达到模型请求上限，原历史保留")
            quota["used"] += 1
        if control:
            control.reserve("model")
            control.event("model.started", purpose=purpose, model=request.get("model"), attempt=attempt + 1)
        start = monotonic()
        try:
            def receive():
                response = client.chat.completions.create(**request, **({"stream": True, "stream_options": {"include_usage": True}} if stream else {}))
                return assemble_stream(response, control)[0] if stream else response

            response = interruptible(receive, control) if control else receive()
            usage = field_value(response, "usage")
            if control:
                with control.lock:
                    control.input_tokens += field_value(usage, "prompt_tokens", 0) or 0
                    control.output_tokens += field_value(usage, "completion_tokens", 0) or 0
                control.check()
                control.event("model.finished", purpose=purpose, duration_ms=(monotonic() - start) * 1000)
            return response
        except Exception as exc:
            if isinstance(exc, (BudgetExceeded, ModelResponseError)):
                raise
            code = getattr(exc, "status_code", None)
            temporary = code in (429, 500, 502, 503, 504, 529) or type(exc).__name__ in ("APIConnectionError", "APITimeoutError")
            if control:
                control.event("model.error", purpose=purpose, error_type=type(exc).__name__, status_code=code)
            if attempt or not temporary:
                raise
            headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
            try:
                delay = max(0.1, float(headers.get("retry-after", 1)))
            except (TypeError, ValueError):
                delay = 1
            if control:
                if delay >= control.remaining():
                    raise BudgetExceeded("重试等待将超过本轮时间预算") from exc
                control.event("model.retry", delay=delay)
                if control.cancel.wait(delay):
                    raise RunStopped("重试已取消")
            else:
                Event().wait(min(delay, 5))


def interruptible(function, control):
    """Stop local waiting promptly; a late model response never reaches tool dispatch."""
    mailbox = Queue(maxsize=1)

    def receive():
        try:
            mailbox.put((True, function()))
        except BaseException as exc:
            mailbox.put((False, exc))

    thread = Thread(target=copy_context().run, args=(receive,), daemon=True, name="model-response")
    thread.start()
    try:
        while True:
            control.check()
            try:
                ok, value = mailbox.get(timeout=0.05)
            except Empty:
                continue
            control.check()
            if ok:
                return value
            raise value
    except (KeyboardInterrupt, BudgetExceeded):
        control.cancel.set()
        raise


def protocol_messages(messages):
    """Group recovered results with their calls without changing evidence coordinates."""
    results = {m["tool_call_id"]: m for m in messages if m["role"] == "tool"}
    output = []
    for message in messages:
        if message["role"] == "tool":
            continue
        output.append({key: value for key, value in message.items() if not key.startswith("_")})
        for call in message.get("tool_calls", []):
            result = results.get(call["id"])
            if result is None:
                raise ModelResponseError("工具调用缺少对应结果，请先恢复会话")
            output.append({key: value for key, value in result.items() if not key.startswith("_")})
    return output


def assemble_stream(stream, control):
    text, calls, reason, usage = [], {}, None, None
    try:
        for chunk in stream:
            if control:
                control.check()
            usage = field_value(chunk, "usage") or usage
            choices = field_value(chunk, "choices", [])
            if not choices:
                continue
            choice = choices[0]
            reason = field_value(choice, "finish_reason") or reason
            delta = field_value(choice, "delta")
            content = field_value(delta, "content")
            if content:
                text.append(content)
                if control:
                    control.event("text.delta", text=content)
                    if control.emit_text:
                        control.emit_text(content)
            for part in field_value(delta, "tool_calls", []) or []:
                index = field_value(part, "index")
                if type(index) is not int or index < 0:
                    raise ModelResponseError("工具流索引无效，调用未执行")
                call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                call["id"] += field_value(part, "id", "") or ""
                function = field_value(part, "function")
                for key in ("name", "arguments"):
                    call["function"][key] += field_value(function, key, "") or ""
        if reason not in {"stop", "tool_calls"} or (bool(calls) != (reason == "tool_calls")):
            raise ModelResponseError("回复未完成，工具片段已丢弃")
        if sorted(calls) != list(range(len(calls))):
            raise ModelResponseError("工具流索引不连续，调用未执行")
        records = list(calls.values())
        if len({call["id"] for call in records}) != len(records):
            raise ModelResponseError("工具调用 ID 重复")
        for call in records:
            if not call["id"] or not call["function"]["name"]:
                raise ModelResponseError("工具流缺少名称或 ID")
            try:
                arguments = json.loads(call["function"]["arguments"])
            except ValueError as exc:
                raise ModelResponseError("工具参数流未完成，调用未执行") from exc
            if not isinstance(arguments, dict):
                raise ModelResponseError("工具参数必须是对象")
        message = SimpleNamespace(content="".join(text) or None, role="assistant",
                                  tool_calls=[SimpleNamespace(id=call["id"], function=SimpleNamespace(**call["function"])) for call in records])
        message.model_dump = lambda **_: {"role": "assistant", "content": message.content, "tool_calls": records}
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=reason)], usage=usage), bool(text)
    except Exception as exc:
        if text and not isinstance(exc, BudgetExceeded):
            if control:
                control.event("text.incomplete", error_type=type(exc).__name__)
            raise ModelResponseError("回复中断，已显示的文字未完成，工具片段未执行") from exc
        raise
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()
