"""Chapter 5: let the agent maintain a checklist for complex tasks."""

import json

import s01_agent_loop as s01
import s02_tool_use as s02
import s03_permission as s03
import s04_hooks as s04


MAX_TODOS = 20
REMINDER_ROUNDS = 3
MAX_MODEL_CALLS = 16
STATUS_MARKERS = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}
TOOL_INSTRUCTION = (
    s03.TOOL_INSTRUCTION
    + "自行判断任务是否需要清单。简单任务可以直接做，复杂任务先用 todo_write 列出步骤。"
    "清单在本次会话内保留，继续当前任务时更新原清单，切换到新任务时替换或清空原清单。"
    "每次更新提交完整清单，同时最多一个进行中项。只把实际完成的步骤标为 completed，"
    "未执行、被拒绝或验证失败的步骤保留为未完成。"
)
TOOLS = [*s02.TOOLS, {
    "type": "function",
    "function": {
        "name": "todo_write",
        "description": "Replace the current checklist for a multi-step task. Send the full list, or [] to clear it.",
        "parameters": {
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "maxItems": MAX_TODOS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string", "minLength": 1},
                            "status": {"type": "string", "enum": list(STATUS_MARKERS)},
                        },
                        "required": ["content", "status"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["todos"],
            "additionalProperties": False,
        },
    },
}]


class TodoManager:
    def __init__(self):
        self.todos = []
        self.rounds_without_update = 0

    def update(self, todos):
        if not isinstance(todos, list) or len(todos) > MAX_TODOS:
            return {"error": f"'todos' must be a list of at most {MAX_TODOS} items"}

        validated = []
        for item in todos:
            if not isinstance(item, dict) or set(item) != {"content", "status"}:
                return {"error": "Each todo must have 'content' and 'status'"}
            content, status = item["content"], item["status"]
            if not isinstance(content, str) or not content.strip() or not content.strip().isprintable():
                return {"error": "Todo content must be non-empty, single-line text"}
            if not isinstance(status, str) or status not in STATUS_MARKERS:
                return {"error": "Todo status must be pending, in_progress, or completed"}
            validated.append({"content": content.strip(), "status": status})
        if sum(item["status"] == "in_progress" for item in validated) > 1:
            return {"error": "At most one todo can be in progress"}

        self.todos = validated
        print("[TodoWrite] 当前清单" if self.todos else "[TodoWrite] 清单已清空")
        for item in self.todos:
            print(f"  {STATUS_MARKERS[item['status']]} {item['content']}")
        return {"todos": self.todos}

    def dispatch(self, call, workspace):
        if call.function.name != "todo_write":
            return s02.execute_tool(call, workspace)
        try:
            args = json.loads(call.function.arguments)
        except json.JSONDecodeError:
            return {"error": "Tool arguments must be valid JSON"}
        if not isinstance(args, dict) or set(args) != {"todos"}:
            return {"error": "Expected an object containing only 'todos'"}
        return self.update(args["todos"])

    def start_turn(self, _query):
        self.rounds_without_update = 0

    def after_tool_round(self, results):
        has_open_todos = any(item["status"] != "completed" for item in self.todos)
        updated = any(call.function.name == "todo_write" and "todos" in result for call, result in results)
        if updated or not has_open_todos:
            self.rounds_without_update = 0
            return
        self.rounds_without_update += 1
        if self.rounds_without_update >= REMINDER_ROUNDS:
            results[-1][1]["reminder"] = "当前清单还有未完成项，请根据实际进展更新 todo_write。"
            self.rounds_without_update = 0


def check_permission(call, workspace):
    if call.function.name == "todo_write":
        return None
    return s03.check_permission(call, workspace)


if __name__ == "__main__":
    todo = TodoManager()
    hooks = s04.create_hooks(permission_hook=check_permission)
    hooks.register("UserPromptSubmit", todo.start_turn)
    s01.main(
        chapter="s05 TodoWrite",
        tools=TOOLS,
        tool_executor=lambda call, workspace: s04.execute_tool(hooks, call, workspace, dispatch=todo.dispatch),
        tool_instruction=TOOL_INSTRUCTION,
        on_prompt=lambda query: hooks.trigger("UserPromptSubmit", query),
        on_stop=lambda messages: hooks.trigger("Stop", messages),
        after_tool_round=todo.after_tool_round,
        max_model_calls=MAX_MODEL_CALLS,
    )
