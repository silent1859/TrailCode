"""Chapter 3: ask before writing files or running commands."""

import s01_agent_loop as s01
import s02_tool_use as s02
from execution_runtime import CURRENT_RUN, ApprovalCancelled
from schema_validation import error_result


READ_ONLY_TOOLS = {"glob", "grep", "read_file"}
CONFIRM_TOOLS = {"write_file", "edit_file", "run_command"}
ARGUMENT_LABELS = {
    "command": "命令",
    "run_in_background": "后台运行",
    "path": "相对路径",
    "content": "新文件内容",
    "old_text": "待替换的原文",
    "new_text": "替换后的内容",
}
TOOL_INSTRUCTION = (
    "按路径找文件用 glob，按内容定位用 grep，查看具体代码用 read_file。"
    "创建文件用 write_file，编辑已有文件时先读取，再用 edit_file。"
    "写文件、编辑文件和运行命令需要用户逐次确认。"
    "收到 permission_denied 时，说明该操作未执行，不要重试或绕过该决定。"
)


def ask_permission(tool_name, args, workspace, *, target=None):
    control = CURRENT_RUN.get()
    if control and control.confirm:
        with control.span("approval", tool=tool_name):
            return control.confirm(tool_name, args, workspace, target=target)
    print(f"\n{tool_name} 请求执行")
    print(f"  工作目录 {workspace}")
    if target is not None:
        print(f"  目标文件 {str(target)!r}")
    for key, value in args.items():
        # Show the entire argument with line breaks and control characters escaped.
        label = ARGUMENT_LABELS.get(key, repr(key))
        print(f"  {label} {value!r}")
    try:
        if control:
            with control.span("approval", tool=tool_name):
                answer = input("允许本次操作？ [y/N] ")
        else:
            answer = input("允许本次操作？ [y/N] ")
    except EOFError:
        return False
    except KeyboardInterrupt:
        raise ApprovalCancelled() from None
    return answer.strip().lower() in {"y", "yes"}


def check_permission(call, workspace, *, command_parameters=None, confirm=None):
    """Return None when allowed, or a tool result describing the block."""
    name = call.function.name
    if name in READ_ONLY_TOOLS:
        return None
    if name not in CONFIRM_TOOLS:
        return {"error": f"No permission rule for tool: {name}"}

    target = None
    try:
        args = s02.parse_tool_arguments(call, command_parameters if name == "run_command" else None)
        for key, value in args.items():
            if key == "run_in_background":
                if type(value) is not bool:
                    raise ValueError("'run_in_background' must be a boolean")
            elif not isinstance(value, str):
                raise ValueError(f"'{key}' must be a string")
        if name == "run_command":
            if not args["command"].strip():
                raise ValueError("'command' must be a non-empty string")
        else:
            target = s02.workspace_path(workspace, args["path"])
            if name == "edit_file" and not args["old_text"]:
                raise ValueError("'old_text' must be a non-empty string")
    except (OSError, RuntimeError, ValueError) as exc:
        return error_result(exc)

    from security_runtime import ExecutionPolicy, check_tool_call

    blocked = check_tool_call(call, workspace)
    if blocked is not None:
        return blocked
    if name == "run_command":
        decision = ExecutionPolicy(workspace).check_command(args["command"])
        from execution_runtime import report

        report(f"[安全检查] {decision.action}：{decision.reason}")

    if not (confirm or ask_permission)(name, args, workspace, target=target):
        return {"status": "permission_denied", "error": "User declined. The tool was not executed."}
    return None


def execute_tool(call, workspace):
    blocked = check_permission(call, workspace)
    if blocked is not None:
        return blocked
    return s02.execute_tool(call, workspace)


if __name__ == "__main__":
    s01.main(
        chapter="s03 Permission",
        tools=s02.TOOLS,
        tool_executor=execute_tool,
        tool_instruction=TOOL_INSTRUCTION,
    )
