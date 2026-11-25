"""Chapter 4: register callbacks for user input, tool use, and turn completion."""

from time import perf_counter

import s01_agent_loop as s01
import s02_tool_use as s02
import s03_permission as s03


EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")


class HookRegistry:
    def __init__(self):
        self.callbacks = {event: [] for event in EVENTS}

    def register(self, event, callback):
        self.callbacks[event].append(callback)

    def trigger(self, event, *args):
        """PreToolUse can block with a tool result; other events notify every callback."""
        for callback in self.callbacks[event]:
            try:
                result = callback(*args)
            except Exception as exc:
                print(f"[{event}] 钩子失败 ({type(exc).__name__})")
                if event == "PreToolUse":
                    return {"error": "PreToolUse failed. The tool was not executed."}
                continue
            if event == "PreToolUse" and result is not None:
                return result
        return None


def execute_tool(hooks, call, workspace, *, dispatch=s02.execute_tool, journal=None, background=None,
                 additional_approval=None, dispatch_with_operation=None):
    approval_required = call.function.name in s03.CONFIRM_TOOLS or (
        additional_approval is not None and additional_approval(call)
    )
    operation = journal.tool_requested(call, approval_required) if journal is not None else None
    run_later = background is not None and background.requested(call)
    if run_later and background.is_full():
        blocked = {"error": f"The session already has {background.limit} active background commands"}
    else:
        blocked = hooks.trigger("PreToolUse", call, workspace)
    if blocked is not None:
        if journal is not None:
            journal.tool_blocked(operation, call, blocked)
        return blocked

    if journal is not None:
        journal.tool_started(operation, approval_required)
    started = perf_counter()
    try:
        if run_later:
            return background.start(
                operation, call, workspace,
                lambda result: hooks.trigger("PostToolUse", call.function.name, result, (perf_counter() - started) * 1_000),
            )
        result = (dispatch(call, workspace) if dispatch_with_operation is None
                  else dispatch_with_operation(call, workspace, operation))
    except BaseException:
        if journal is not None:
            journal.tool_interrupted(operation)
        raise
    elapsed_ms = (perf_counter() - started) * 1_000
    if journal is not None:
        journal.tool_finished(operation, call, result)
    hooks.trigger("PostToolUse", call.function.name, result, elapsed_ms)
    return result


def log_prompt(query):
    print(f"[UserPromptSubmit] 收到任务 ({len(query)} 字符)")


def log_tool_result(name, result, elapsed_ms):
    failed = "error" in result or result.get("exit_code", 0) != 0
    status = "失败" if failed else "完成"
    print(f"[PostToolUse] {name} {status} ({elapsed_ms:.0f} ms)")


def log_turn_end(turn_messages):
    tool_count = sum(message["role"] == "tool" for message in turn_messages)
    print(f"[Stop] 本轮结束，共处理 {tool_count} 次工具请求")


def create_hooks(*, permission_hook=s03.check_permission):
    hooks = HookRegistry()
    hooks.register("UserPromptSubmit", log_prompt)
    hooks.register("PreToolUse", permission_hook)
    hooks.register("PostToolUse", log_tool_result)
    hooks.register("Stop", log_turn_end)
    return hooks


if __name__ == "__main__":
    hooks = create_hooks()
    s01.main(
        chapter="s04 Hooks",
        tools=s02.TOOLS,
        tool_executor=lambda call, workspace: execute_tool(hooks, call, workspace),
        tool_instruction=s03.TOOL_INSTRUCTION,
        on_prompt=lambda query: hooks.trigger("UserPromptSubmit", query),
        on_stop=lambda messages: hooks.trigger("Stop", messages),
    )
