"""Chapter 6: delegate a synchronous coding task with an independent context."""

from collections import deque
from contextlib import nullcontext
from functools import partial
import json
from types import SimpleNamespace

import s01_agent_loop as s01
import s02_tool_use as s02
import s03_permission as s03
import s04_hooks as s04
import s05_todo_write as s05


MAX_SUBAGENT_MODEL_CALLS = 8
MAX_RETURNED_EVIDENCE = 12
TOOLS = [*s05.TOOLS, {
    "type": "function",
    "function": {
        "name": "task",
        "description": "Delegate an investigation, review, or coding task and wait for its report and tool evidence.",
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string", "minLength": 1,
                    "description": "Self-contained task with scope, relevant project constraints, and expected evidence",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
}]
TOOL_INSTRUCTION = (
    s05.TOOL_INSTRUCTION
    + "可以用 task 委派一项独立的调查、审查或代码实现。任务描述需自包含，传入目标、验收条件及相关项目约束。"
    "子 Agent 共享工作目录，写文件、编辑与命令执行仍需逐次确认。"
    "根据它返回的实际改动、验证结果和证据决定如何继续。子 Agent 自有历史，ref_id 只在它的上下文内使用。"
    "队友报告相反时先核对工作目录、代码指纹、文件行号和实际命令回执。"
    "复查同一问题并取得新的验证证据后再决定，不按多数票完成任务。只有用户意图仍有歧义且会影响修改位置时才询问用户。"
)


def run_subagent(client, model, prompt, workspace, *, context_chars=None, parent_journal=None, parent_execution=None,
                 journal_scope=None, allowed_tools=None, confirm=None, stop_requested=None, context_window=None, output_tokens=4096):
    from openai import APIError
    from s08_context_compact import CONTEXT_TOOLS, ContextManager

    messages = [
        {"role": "system", "content": (
            f"你是执行同步委派的编程助手，工作目录为 {workspace}。"
            + s03.TOOL_INSTRUCTION
            + "按委派范围工作。最终报告实际改动和文件行号、实际运行的命令及其结果、未完成或被拒绝的操作。"
            "旧历史摘要供核对。需要原文时用 read_context_source，优先使用 source_spans。"
            "摘要有疑点时先用可见证据核对，需要回查时指定 summary_item_id，证据充分用 correct_summary。"
            "交回主 Agent 的证据优先用文件行号和实际执行编号。"
        )},
        {"role": "user", "content": prompt},
    ]
    private_tools = {tool["function"]["name"] for tool in CONTEXT_TOOLS}
    allowed = set(s02.TOOL_HANDLERS) if allowed_tools is None else allowed_tools
    tools = [entry for entry in s02.TOOLS if entry["function"]["name"] in allowed]
    tools.extend(CONTEXT_TOOLS)
    evidence = deque(maxlen=MAX_RETURNED_EVIDENCE)
    evidence_count = 0

    def permission_hook(call, root):
        name = call.function.name
        if name in private_tools:
            return None
        if name not in allowed:
            return {"error": f"Tool is unavailable to this agent: {name}"}
        if name in s03.CONFIRM_TOOLS:
            print("[Subagent] 以下是子 Agent 请求的操作")
        return s03.check_permission(call, root, confirm=confirm)

    hooks = s04.create_hooks(permission_hook=permission_hook)
    session = journal_scope
    if session is None:
        session = (parent_journal.delegate(model, prompt, parent_execution) if parent_journal is not None
                   else nullcontext())
    print("[Subagent] 开始委派任务")
    result = {}
    try:
        with session as journal:
            from execution_runtime import CURRENT_RUN

            parent_control = CURRENT_RUN.get()
            context = ContextManager(context_chars, context_window=context_window or getattr(parent_control, "context_window", None),
                                     output_tokens=getattr(parent_control, "requested_output_tokens", output_tokens), journal=journal)
            todo = SimpleNamespace(todos=[])
            if journal is not None:
                result["context_id"] = str(journal.context_id)
                journal.record_history = context.index
                journal.record_history(messages)

            def dispatch(call, root):
                name = call.function.name
                if name in private_tools:
                    return context.dispatch(call, root)
                if name == "run_command":
                    return s01.execute_tool(call, root, full_output=True)
                return s02.execute_tool(call, root, edit_details=True)

            def execute(call, root):
                return s04.execute_tool(hooks, call, root, dispatch=dispatch, journal=journal)

            def record_results(results):
                nonlocal evidence_count
                for call, output in results:
                    if call.function.name in s03.CONFIRM_TOOLS:
                        status = output.get("status") or ("failed" if "error" in output or output.get("exit_code", 0)
                                                         else "succeeded")
                        evidence.append({"tool": call.function.name, "status": status, **{
                            key: output[key] for key in ("path", "start_line", "changed", "exit_code", "execution_id",
                                                        "workdir", "workspace_fingerprint", "code_changed_during_command")
                            if key in output
                        }})
                        evidence_count += 1

            summary = s01.agent_loop(
                client, model, messages, workspace, tools=tools, tool_executor=execute,
                max_model_calls=MAX_SUBAGENT_MODEL_CALLS, journal=journal,
                after_tool_round=record_results,
                prepare_request=context.request_builder(todo),
                on_model_response=context.note_model_response,
                stop_requested=stop_requested,
            )
            final = messages[-1]
            completed = final["role"] == "assistant" and bool((final.get("content") or "").strip())
            result["summary" if completed else "error"] = s01.preview(summary)
    except APIError as exc:
        result["error"] = f"Subagent model request failed ({type(exc).__name__})"
    if evidence:
        result["tool_evidence"] = list(evidence)
    if evidence_count > MAX_RETURNED_EVIDENCE:
        result["omitted_tool_evidence"] = evidence_count - MAX_RETURNED_EVIDENCE
    print("[Subagent] 委派未完成" if "error" in result else "[Subagent] 委派结束")
    return result


def dispatch_parent_tool(client, model, dispatch, call, workspace, operation, *, journal=None, context_chars=None):
    if call.function.name != "task":
        return dispatch(call, workspace)
    try:
        args = json.loads(call.function.arguments)
    except json.JSONDecodeError:
        return {"error": "Tool arguments must be valid JSON"}
    if not isinstance(args, dict) or set(args) != {"prompt"}:
        return {"error": "Expected an object containing only 'prompt'"}
    prompt = args["prompt"]
    if not isinstance(prompt, str) or not prompt.strip():
        return {"error": "'prompt' must be a non-empty string"}
    return run_subagent(client, model, prompt.strip(), workspace, context_chars=context_chars,
                        parent_journal=journal, parent_execution=operation)


def check_permission(call, workspace):
    if call.function.name == "task":
        return None
    return s05.check_permission(call, workspace)


def main(*, chapter="s06 Subagent", extra_tools=(), internal_handlers=None,
         extra_instruction="", parser=None, args=None, prepare_request=None, full_command_output=False,
         on_complete=None, handle_command=None, journal=None, background=None, on_model_response=None, scheduler=None,
         team=None, mcp_enabled=False, workflow_enabled=False):
    todo = s05.TodoManager()
    if journal is not None:
        todo.update(journal.runtime_state.get("todos", []))
        journal.state_providers["todos"] = lambda: todo.todos
    goal = None
    if getattr(args, "goal_enabled", False):
        from dataclasses import asdict
        from goal_runtime import GoalController, GoalState

        goal = GoalController(args.max_goal_blocks)
        if journal is not None:
            saved_goal = journal.runtime_state.get("goal")
            if saved_goal:
                goal.state = GoalState(**saved_goal)
                if goal.state.status == "active":
                    goal.pause("从检查点恢复，请显式 /goal resume")
            journal.state_providers["goal"] = lambda: asdict(goal.state) if goal.state else None
    internal_handlers = internal_handlers or {}

    def permission_hook(call, workspace):
        if workflow_enabled and call.function.name == "Workflow":
            return None
        if scheduler is not None and call.function.name == "schedule_cron":
            return scheduler.check_permission(call, workspace)
        if call.function.name in internal_handlers:
            return None
        if background is not None and call.function.name == "run_command":
            return s03.check_permission(call, workspace, command_parameters=background.command_tool["function"]["parameters"])
        return check_permission(call, workspace)

    def dispatch_local(call, workspace):
        handler = internal_handlers.get(call.function.name)
        if handler is not None:
            return handler(call, workspace)
        if full_command_output and call.function.name == "run_command":
            return s01.execute_tool(call, workspace, full_output=True, allow_background_parameter=background is not None)
        if full_command_output and call.function.name == "edit_file":
            return s02.execute_tool(call, workspace, edit_details=True)
        return todo.dispatch(call, workspace)

    hooks = s04.create_hooks(permission_hook=permission_hook)
    hooks.register("UserPromptSubmit", todo.start_turn)

    additional_approval = scheduler.approval_required if scheduler is not None else None

    def parent_dispatch(client, model):
        def dispatch(call, workspace):
            if workflow_enabled and call.function.name == "Workflow":
                return dispatch_workflow(client, model, call, workspace)
            return dispatch_local(call, workspace)

        return partial(dispatch_parent_tool, client, model, dispatch, journal=journal,
                       context_chars=getattr(args, "context_chars", None))

    def make_tool_executor(client, model):
        return partial(s04.execute_tool, hooks, dispatch_with_operation=parent_dispatch(client, model),
                       journal=journal, background=background, additional_approval=additional_approval)

    available_tools = [background.command_tool if background is not None and tool["function"]["name"] == "run_command"
                       else tool for tool in TOOLS]
    available_tools.extend(extra_tools)
    if workflow_enabled:
        from workflow_runtime import WORKFLOW_INSTRUCTION, WORKFLOW_TOOL, dispatch_workflow

        available_tools.append(WORKFLOW_TOOL)
        extra_instruction += WORKFLOW_INSTRUCTION

    make_tool_pool = None
    if mcp_enabled:
        from mcp_runtime import MCPState
        from s14_mcp_plugin import MCP_INSTRUCTION, build_tool_pool

        extra_instruction += MCP_INSTRUCTION

        def make_tool_pool(client, model):
            mcp = MCPState(available_tools, {})
            return partial(build_tool_pool, mcp, permission_hook=permission_hook,
                           dispatch_with_operation=parent_dispatch(client, model), journal=journal,
                           background=background, additional_approval=additional_approval)

    s01.main(
        chapter=chapter,
        tools=available_tools,
        tool_instruction=TOOL_INSTRUCTION + extra_instruction,
        on_prompt=lambda query: hooks.trigger("UserPromptSubmit", query),
        on_stop=lambda messages: hooks.trigger("Stop", messages),
        after_tool_round=todo.after_tool_round,
        max_model_calls=getattr(args, "max_model_calls", s05.MAX_MODEL_CALLS),
        goal=goal,
        make_tool_executor=make_tool_executor if make_tool_pool is None else None,
        make_tool_pool=make_tool_pool,
        parser=parser,
        args=args,
        prepare_request=(partial(prepare_request, todo=todo) if prepare_request is not None else None),
        on_complete=on_complete,
        on_model_response=on_model_response,
        handle_command=handle_command,
        journal=journal,
        background=background,
        scheduler=scheduler,
        team=team,
    )


if __name__ == "__main__":
    main()
