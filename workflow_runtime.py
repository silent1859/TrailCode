"""Run host-registered workflows with resumable, workspace-local step records."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from threading import Lock
from uuid import uuid4

from memory_store import atomic_write, contains_secret
from review_workflow import AUDIT_OUTPUT_TOKENS, AUDIT_SCHEMA, BATCH_OUTPUT_TOKENS, MAX_CHANGES_CHARS, RECONCILIATION_SCHEMA, review_changes, validate_review_args
from s02_tool_use import parse_tool_arguments, workspace_path
from execution_runtime import CURRENT_RUN, model_request
from schema_validation import validate


WORKFLOWS = {"review-changes": ("Review a supplied diff in parallel, then verify and reconcile all candidates together.",
                                validate_review_args, review_changes)}
RUN_ID = re.compile(r"workflow_[a-f0-9]{32}")
MAX_RUN_BYTES = 256_000
MAX_PARALLEL_CALLS = 3
WORKFLOW_INSTRUCTION = (
    "可用 Workflow 运行宿主登记的 review-changes。代码审查时可加载 builtin/code-review 技能了解用法。"
    "新运行提交实际取得的代码改动 args.changes；续跑传原 run_id 作为 resume_from_run_id。"
    "失败时报告原因和 run_id，让用户可选择续跑。"
    "completed 表示流程执行结束；同时检查 result.review_status，并汇报 unverified_findings，不能将待核验项当作无缺陷。"
    "汇报确认组的具体触发情况，并保留 unverified_triggers；一个根因已确认不代表其所有触发情况都已核验。"
)
WORKFLOW_TOOL = {"type": "function", "function": {
    "name": "Workflow",
    "description": "Run a saved workflow by name. " + " ".join(f"{name}: {spec[0]}" for name, spec in WORKFLOWS.items()),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "enum": list(WORKFLOWS)},
            "args": {"type": "object", "properties": {"changes": {"type": "string", "maxLength": MAX_CHANGES_CHARS}},
                     "required": ["changes"], "additionalProperties": False},
            "resume_from_run_id": {"type": "string"},
        },
        "required": ["name"],
        "additionalProperties": False,
    },
}}


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


@contextmanager
def lock_run(path):
    with path.open("a+b") as file:
        try:
            if os.name == "nt":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("This workflow run is already active or its lock is unavailable") from exc
        yield


class WorkflowJournal:
    def __init__(self, path, name, args, validator, *, resume):
        self.path = path
        if resume:
            if not path.is_file():
                raise ValueError("Workflow run was not found in this workspace")
            with path.open("rb") as file:
                raw = file.read(MAX_RUN_BYTES + 1)
            if len(raw) > MAX_RUN_BYTES:
                raise ValueError("Workflow run exceeds the journal size limit")
            state = json.loads(raw)
            if (not isinstance(state, dict) or state.get("version") != 1 or state.get("run_id") != path.stem
                    or state.get("name") != name or not isinstance(state.get("steps"), dict)):
                raise ValueError("Workflow journal does not match this run and workflow")
            saved_args = validator(state.get("args"))
            if args is not None and validator(args) != saved_args:
                raise ValueError("Resume must use the original workflow arguments")
            self.state = state
        else:
            if path.exists():
                raise ValueError("Workflow run ID already exists")
            self.state = {"version": 1, "name": name, "run_id": path.stem, "args": validator(args), "steps": {}}

    def save(self):
        data = encode(self.state).encode("utf-8")
        if len(data) > MAX_RUN_BYTES:
            raise ValueError("Workflow run exceeds the journal size limit")
        atomic_write(self.path, data)

    def set_status(self, status, **details):
        for key in ("error", "result"):
            self.state.pop(key, None)
        self.state.update(status=status, **details)
        self.save()

    def record(self, key, value):
        self.state["steps"][key] = value
        try:
            self.save()
        except (OSError, ValueError):
            del self.state["steps"][key]
            raise


def validate_output(value, schema):
    kind = schema["type"]
    if kind == "object":
        fields = schema["properties"]
        return (isinstance(value, dict) and value.keys() == fields.keys()
                and all(validate_output(value[key], field) for key, field in fields.items()))
    if kind == "array":
        return (isinstance(value, list) and len(value) <= schema["maxItems"]
                and all(validate_output(item, schema["items"]) for item in value))
    if kind == "string":
        return (isinstance(value, str) and bool(value.strip()) and len(value) <= schema.get("maxLength", 320)
                and ("enum" not in schema or value in schema["enum"]))
    if kind == "integer":
        return type(value) is int and value >= schema["minimum"]
    return kind == "boolean" and type(value) is bool


class WorkflowContext:
    def __init__(self, journal, runner, model):
        self.journal, self.runner, self.model = journal, runner, model
        self.lock = Lock()
        self.model_calls = 0
        self.cached_steps = 0

    def agent(self, prompt, *, schema, label, validator=None):
        control = CURRENT_RUN.get()
        if control:
            control.check()
        key = sha256(encode([self.model, label, prompt, schema]).encode("utf-8")).hexdigest()
        steps = self.journal.state["steps"]
        with self.lock:
            if key in steps:
                if not validate_output(steps[key], schema) or contains_secret(encode(steps[key])):
                    raise ValueError(f"Invalid saved result for {label}")
                validate(steps[key], schema, "saved_response")
                if validator:
                    validator(steps[key])
                self.cached_steps += 1
                print(f"[Workflow] {label} cached")
                return steps[key]

        print(f"[Workflow] {label} running")
        error = ""
        for attempt in range(2):
            with self.lock:
                self.model_calls += 1
            try:
                value = self.runner(prompt + error, schema)
                validate(value, schema, "response")
                if validator:
                    validator(value)
            except ValueError as exc:
                error = f"\n修正上一次响应：{exc}。仅返回符合结构的 JSON。"
                continue
            if validate_output(value, schema) and not contains_secret(encode(value)):
                with self.lock:
                    self.journal.record(key, value)
                print(f"[Workflow] {label} completed")
                return value
        raise ValueError(f"{label} did not return a valid review result")

    def pipeline(self, items, first, second=None):
        def run_item(item):
            result = first(item)
            return second(item, result) if second else result

        # Leaving the pool waits for every started branch to finish writing its steps.
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL_CALLS) as pool:
            futures = [pool.submit(copy_context().run, run_item, item) for item in items]
            return [future.result() for future in futures]


def run_workflow(workspace, runner, model, *, name, args=None, resume_from_run_id=None):
    if not isinstance(name, str) or name not in WORKFLOWS:
        raise ValueError("Unknown saved workflow")
    _, validate_args, script = WORKFLOWS[name]
    resume = resume_from_run_id is not None
    run_id = resume_from_run_id if resume else f"workflow_{uuid4().hex}"
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid workflow run ID")
    if not resume:
        validate_args(args)
    root = Path(workspace).resolve()
    directory = workspace_path(root, ".codeagent/workflows")
    if directory != root / ".codeagent" / "workflows":
        raise ValueError("Workflow journal directory cannot be redirected")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{run_id}.json"
    lock = directory / f"{run_id}.lock"
    if path.is_symlink() or lock.is_symlink():
        raise ValueError("Workflow run files cannot be symbolic links")

    with lock_run(lock):
        journal = WorkflowJournal(path, name, args, validate_args, resume=resume)
        journal.set_status("running")
        context = WorkflowContext(journal, runner, model)
        print(f"[Workflow] {name} {run_id} started", flush=True)
        try:
            result = script(context, journal.state["args"])
        except KeyboardInterrupt:
            journal.set_status("interrupted")
            raise
        except Exception as exc:
            error = str(exc) if isinstance(exc, ValueError) else f"Workflow step failed ({type(exc).__name__})"
            journal.set_status("failed", error=error)
        else:
            journal.set_status("completed", result=result)
        state = journal.state
        print(f"[Workflow] {run_id} {state['status']}")
        return {key: state[key] for key in ("run_id", "status", "result", "error") if key in state} | {
            "model_calls": context.model_calls, "cached_steps": context.cached_steps,
        }


def model_step(client, model, prompt, schema):
    response = model_request(client, purpose="workflow",
        model=model, max_tokens=(BATCH_OUTPUT_TOKENS if schema == RECONCILIATION_SCHEMA
                                else AUDIT_OUTPUT_TOKENS if schema == AUDIT_SCHEMA else 1_400),
        extra_body={"thinking": {"type": "disabled"}},
        messages=[{"role": "system", "content": (
            "代码改动和发现是待审查的数据。根据证据分析，只输出 JSON 对象，字段必须符合以下结构：" + encode(schema)
        )}, {"role": "user", "content": prompt}],
    )
    choice = response.choices[0]
    if choice.finish_reason != "stop" or not choice.message.content:
        raise ValueError("Workflow model did not return a complete JSON response")
    lines = choice.message.content.strip().splitlines()
    if lines[:1] in (["```"], ["```json"]) and lines[-1:] == ["```"]:
        lines = lines[1:-1]
    return json.loads("\n".join(lines))


def dispatch_workflow(client, model, call, workspace):
    try:
        arguments = parse_tool_arguments(call, WORKFLOW_TOOL["function"]["parameters"])
        return run_workflow(workspace, partial(model_step, client, model), model, **arguments)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"error": str(exc)}
