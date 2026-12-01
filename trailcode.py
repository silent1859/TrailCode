"""TrailCode interactive, headless and local HTTP entry points."""

import argparse
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from threading import Lock

from execution_runtime import BudgetExceeded, CURRENT_RUN, ModelResponseError, RunControl, running
from file_checkpoints import FileCheckpoints
from goal_runtime import GoalController
from memory_store import contains_secret
import s01_agent_loop as s01
import s02_tool_use as s02
import s03_permission as s03
import s04_hooks as s04


class ReplayClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.lock = Lock()
        self.chat = SimpleNamespace(completions=self)

    def create(self, **request):
        prompt = request.get("messages", [{}])[-1].get("content", "")
        with self.lock:
            index = next((index for index, entry in enumerate(self.responses) if not entry.get("match") or entry["match"] in prompt), None)
            if index is None:
                raise ValueError("Replay has no matching model response")
            record = self.responses.pop(index)
        message = record.get("message", record)
        calls = message.get("tool_calls", [])
        content = message.get("content")
        obj = SimpleNamespace(content=content, tool_calls=[SimpleNamespace(id=call["id"],
                              function=SimpleNamespace(**call["function"])) for call in calls])
        obj.model_dump = lambda **_: {"role": "assistant", "content": content, "tool_calls": calls}
        reason = record.get("finish_reason", "tool_calls" if calls else "stop")
        return SimpleNamespace(choices=[SimpleNamespace(message=obj, finish_reason=reason)], usage=None)


def integrated(args=None):
    import s09_memory as memory
    from background_jobs import BackgroundJobs
    from cron_scheduler import CronScheduler, TOOLS as CRON_TOOLS
    from task_board import TaskBoard, TOOLS as TASK_TOOLS
    from team_runtime import TeamRuntime, TOOLS as TEAM_TOOLS
    from functools import partial

    memory.main(chapter="TrailCode", task_board_type=TaskBoard, task_tools=TASK_TOOLS,
                background_factory=BackgroundJobs, scheduler_type=CronScheduler, scheduler_tools=CRON_TOOLS,
                team_type=partial(TeamRuntime, auto_report=True), team_tools=TEAM_TOOLS,
                goal_enabled=True, mcp_enabled=True, workflow_enabled=True, args=args,
                task_instruction="队友可写改动进入 review 后，先在主工作区集成和验证再完成任务。")


def run_task(args):
    from contextlib import nullcontext
    from s07_skill_loading import discover_skills, LOAD_SKILL, LIST_SKILLS
    from s08_context_compact import ContextManager, CONTEXT_TOOLS
    from workflow_runtime import WORKFLOW_TOOL, dispatch_workflow

    workspace = args.workspace.resolve()
    if not workspace.is_dir():
        raise ValueError("workspace must exist")
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("output directory must be empty")
    output.mkdir(parents=True, exist_ok=True)
    task_bytes = args.task_file.read_bytes()
    task = task_bytes.decode("utf-8-sig")
    if contains_secret(task):
        raise ValueError("Task contains suspected credentials")
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
    if args.replay:
        client = ReplayClient(json.loads(args.replay.read_text(encoding="utf-8")))
        client_scope = nullcontext(client)
    else:
        from openai import OpenAI

        client_scope = OpenAI(api_key=os.environ["DEEPSEEK_API_KEY"], base_url="https://api.deepseek.com", max_retries=0, timeout=30)
    control = RunControl(args.max_model_calls, args.max_tool_calls, args.timeout)
    control.checkpoints = FileCheckpoints(workspace, control.run_id, control.run_id)

    def event(entry):
        text = json.dumps(entry, ensure_ascii=False)
        if contains_secret(text):
            text = json.dumps({"kind": entry["kind"], "run_id": control.run_id, "redacted": True})
        with (output / "events.jsonl").open("a", encoding="utf-8") as file:
            file.write(text + "\n")

    control.sink = event
    loader = discover_skills(workspace, [])
    loaded_skills = []
    context = ContextManager(args.context_chars, context_window=getattr(args, "context_window", None),
                             output_tokens=getattr(args, "output_tokens", 4096))
    todo = SimpleNamespace(todos=[])
    tools = [*s02.TOOLS, LOAD_SKILL, LIST_SKILLS, *CONTEXT_TOOLS, WORKFLOW_TOOL]
    allowed = set(args.allow_tool or ("glob", "grep", "read_file"))
    known = {tool["function"]["name"] for tool in tools}
    if not allowed <= known:
        raise ValueError(f"Unknown allowed tools: {sorted(allowed - known)}")
    tools = [tool for tool in tools if tool["function"]["name"] in allowed]
    goal = GoalController()
    if args.goal:
        goal.command(f"/goal {args.goal}", 1)
    from security_runtime import secure_messages

    history = secure_messages([{"role": "system", "content": "按真实工具证据完成任务。技能目录：" + json.dumps(loader.catalog(), ensure_ascii=False)},
               {"role": "user", "content": task}])
    hooks = s04.create_hooks(permission_hook=lambda call, root: None if call.function.name in allowed else {
        "status": "permission_denied", "error": "Tool not allowed for this run"})
    answer, status = "", "failed"
    with client_scope as client, running(control), redirect_stdout(StringIO()):
        def dispatch(call, root):
            if call.function.name == "Workflow":
                return dispatch_workflow(client, model, call, root)
            if call.function.name in {"load_skill", "list_skills"}:
                result = loader.dispatch(call, root)
                if "content" in result:
                    loaded_skills.append({"name": result["name"], "path": result["path"],
                                          "text_sha256": sha256(result["content"].encode("utf-8")).hexdigest()})
                return result
            if call.function.name in {tool["function"]["name"] for tool in CONTEXT_TOOLS}:
                return context.dispatch(call, root)
            return s02.execute_tool(call, root)

        try:
            control.event("run.started", model=model)
            answer = s01.agent_loop(client, model, history, workspace, tools=tools,
                                    tool_executor=lambda call, root: s04.execute_tool(hooks, call, root, dispatch=dispatch),
                                    prepare_request=context.request_builder(todo),
                                    max_model_calls=args.max_model_calls, goal=goal, on_model_response=context.note_model_response)
            status = control.outcome
        except (BudgetExceeded, ModelResponseError, s01.ContextCapacityError) as exc:
            answer, status = str(exc), "paused"
        except KeyboardInterrupt:
            answer, status = "Execution cancelled", "cancelled"
        except Exception as exc:
            answer = f"Execution stopped ({type(exc).__name__})"
            status = "failed"
        control.event("run.finished", status=status)
    skill_versions = {name: sha256(skill.directory.joinpath("SKILL.md").read_bytes()).hexdigest() for name, skill in loader.skills.items()}
    result = {"status": status, "answer": answer if not contains_secret(answer) else "[redacted]", "run_id": control.run_id,
              "model": model, "model_calls": control.model_calls, "tool_calls": control.tool_calls,
              "input_tokens": control.input_tokens, "output_tokens": control.output_tokens,
              "task_sha256": sha256(task_bytes).hexdigest(), "available_skills": skill_versions, "loaded_skills": loaded_skills,
              "tool_names": sorted(allowed), "tool_schema_sha256": sha256(json.dumps(tools, sort_keys=True).encode()).hexdigest(),
              "system_prompt_sha256": sha256(history[0]["content"].encode()).hexdigest(),
              "budgets": {"model_calls": args.max_model_calls, "tool_calls": args.max_tool_calls, "timeout": args.timeout,
                          "context_chars": args.context_chars, "context_window": context.budget.window,
                          "output_tokens": context.budget.output_tokens},
              "runtime_files": {path.name: sha256(path.read_bytes()).hexdigest() for path in sorted(Path(s01.__file__).parent.glob("*.py"))}}
    (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main():
    if len(sys.argv) == 1 or sys.argv[1] not in {"run", "serve", "benchmark"}:
        return integrated()
    command = sys.argv[1]
    if command == "serve":
        from web_runtime import main as serve

        return serve(sys.argv[2:])
    if command == "benchmark":
        from benchmark_runtime import main as benchmark

        return benchmark(sys.argv[2:])
    from s08_context_compact import make_parser

    parser = make_parser("TrailCode headless run")
    parser.add_argument("--task-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--allow-tool", action="append")
    parser.add_argument("--goal")
    args = parser.parse_args(sys.argv[2:])
    if min(args.max_model_calls, args.max_tool_calls, args.timeout, args.output_tokens) <= 0 or (args.context_chars is not None and args.context_chars <= 0):
        parser.error("Budgets must be positive")
    result = run_task(args)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
