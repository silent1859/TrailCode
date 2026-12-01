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
                 additional_approval=None, dispatch_with_operation=None, retry_tools=frozenset()):
    from execution_runtime import CURRENT_RUN

    control = CURRENT_RUN.get()
    if control:
        control.reserve("tool")
    approval_required = call.function.name in s03.CONFIRM_TOOLS or (
        additional_approval is not None and additional_approval(call)
    )
    operation = journal.tool_requested(call, approval_required) if journal is not None else None
    from security_runtime import check_tool_call

    blocked = check_tool_call(call, workspace)
    run_later = background is not None and background.requested(call)
    if blocked is None:
        if run_later and background.is_full():
            blocked = {"error": f"The session already has {background.limit} active background commands"}
        else:
            try:
                blocked = hooks.trigger("PreToolUse", call, workspace)
            except KeyboardInterrupt:
                from execution_runtime import ApprovalCancelled

                if journal:
                    journal.tool_blocked(operation, call, ApprovalCancelled.result)
                raise ApprovalCancelled() from None
    if blocked is not None:
        if journal is not None:
            journal.tool_blocked(operation, call, blocked)
        return blocked

    if journal is not None:
        journal.tool_started(operation, approval_required)
    started = perf_counter()
    previous_operation = control.operation if control else None
    if control:
        control.operation = operation
        control.event("tool.started", tool=call.function.name, tool_call_id=call.id)
    try:
        if run_later:
            return background.start(
                operation, call, workspace,
                lambda result: hooks.trigger("PostToolUse", call.function.name, result, (perf_counter() - started) * 1_000),
            )
        result = (dispatch(call, workspace) if dispatch_with_operation is None
                  else dispatch_with_operation(call, workspace, operation))
        if call.function.name in retry_tools and result.get("error_type") in {"TimeoutError", "ConnectionError"}:
            if control:
                control.check()
                control.reserve("tool")
                control.event("tool.retry", tool=call.function.name)
            result = (dispatch(call, workspace) if dispatch_with_operation is None
                      else dispatch_with_operation(call, workspace, operation))
    except Exception as exc:
        from postgres_store import DatabaseError

        if isinstance(exc, DatabaseError):
            raise
        result = {"status": "unknown", "error": f"Unexpected tool failure ({type(exc).__name__})",
                  "operation_id": str(operation) if operation else None}
    except BaseException:
        if journal is not None:
            journal.tool_interrupted(operation)
        raise
    finally:
        if control:
            control.operation = previous_operation
    elapsed_ms = (perf_counter() - started) * 1_000
    if journal is not None:
        journal.tool_finished(operation, call, result)
    hooks.trigger("PostToolUse", call.function.name, result, elapsed_ms)
    if control:
        control.event("tool.finished", tool=call.function.name, tool_call_id=call.id,
                      duration_ms=elapsed_ms, result=result)
    if journal is not None:
        journal.save_checkpoint()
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
