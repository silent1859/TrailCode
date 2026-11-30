"""Chapter 14: discover MCP tools and run them through host permission hooks."""

from functools import partial

from mcp_runtime import MCPState, parse_mcp_arguments, HOST_ALLOWED_TOOLS
import s01_agent_loop as s01
import s02_tool_use as s02
import s03_permission as s03
import s04_hooks as s04


MCP_INSTRUCTION = (
    "用 connect_mcp 连接模拟 docs 或 deploy 服务。连接后，下次模型请求会看到 mcp__ 前缀的工具。"
    "按实际工具结果作答，并将模拟服务的结果说明为演示数据。"
)


def build_tool_pool(state, *, permission_hook=s03.check_permission, dispatch_with_operation=None,
                    journal=None, background=None, additional_approval=None):
    tools, handlers, approvals = state.snapshot()
    names = {tool["function"]["name"] for tool in tools}

    def check_permission(call, workspace):
        name = call.function.name
        if name not in names:
            return {"error": f"Unknown tool in this round: {name}"}
        if name in approvals:
            try:
                arguments = parse_mcp_arguments(call, approvals[name])
            except ValueError as exc:
                return {"error": str(exc)}
            if not s03.ask_permission(name, arguments, workspace):
                return {"status": "permission_denied", "error": "User declined. The tool was not executed."}
            return None
        if name == "connect_mcp" or name.startswith("mcp__"):
            return None
        return permission_hook(call, workspace)

    def dispatch(call, workspace, operation):
        handler = handlers.get(call.function.name)
        if handler is not None:
            return handler(call, workspace)
        if dispatch_with_operation is not None:
            return dispatch_with_operation(call, workspace, operation)
        return {"error": f"No handler for tool: {call.function.name}"}

    def approval_required(call):
        return call.function.name in approvals or (additional_approval is not None and additional_approval(call))

    hooks = s04.create_hooks(permission_hook=check_permission)
    execute = partial(s04.execute_tool, hooks, dispatch_with_operation=dispatch, journal=journal,
                      background=background, additional_approval=approval_required,
                      retry_tools=frozenset(f"mcp__{server}__{name}" for server, name in HOST_ALLOWED_TOOLS))
    return tools, execute


def main():
    state = MCPState(s02.TOOLS, s02.TOOL_HANDLERS)
    s01.main(
        chapter="s14 MCP Tools",
        tool_instruction=s03.TOOL_INSTRUCTION + MCP_INSTRUCTION,
        on_prompt=s04.log_prompt,
        on_stop=s04.log_turn_end,
        tool_pool=partial(build_tool_pool, state),
    )


if __name__ == "__main__":
    main()
