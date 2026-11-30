import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from goal_runtime import GoalController, GoalState
from s01_agent_loop import agent_loop


def response(content=None, *, calls=()):
    tool_calls = [{"id": call.id, "type": "function", "function": vars(call.function)} for call in calls]
    message = SimpleNamespace(content=content, tool_calls=calls)
    message.model_dump = lambda **_: {"role": "assistant", "content": content, "tool_calls": tool_calls}
    choice = SimpleNamespace(message=message, finish_reason="tool_calls" if calls else "stop")
    return SimpleNamespace(choices=[choice])


class GoalLoopTest(unittest.TestCase):
    def setUp(self):
        self.goal = GoalController()
        self.goal.state = GoalState("验证命令 python -m unittest 的退出码为 0", history_start=1)
        self.messages = [{"role": "user", "content": "以前的会话，和这个目标无关"},
                         {"role": "user", "content": self.goal.state.condition}]
        self.workspace = Path.cwd()
        self.client = Mock()
        self.model = self.client.chat.completions.create

    def test_missing_evidence_continues_until_command_result(self):
        call = SimpleNamespace(id="verify", function=SimpleNamespace(
            name="run_command", arguments=json.dumps({"command": "python -m unittest"}),
        ))
        executor = Mock(return_value={"exit_code": 0, "stdout": "OK"})
        self.model.side_effect = [
            response("已经完成"),
            response(json.dumps({"ok": False, "reason": "缺少实际退出码", "impossible": False})),
            response(calls=(call,)),
            response("测试退出码为 0"),
            response(json.dumps({"ok": True, "reason": "工具记录的退出码为 0", "impossible": False})),
        ]

        answer = agent_loop(self.client, "offline", self.messages, self.workspace, tool_executor=executor, goal=self.goal)

        self.assertIn("已达成", answer)
        self.assertEqual(self.goal.state.checks, 2)
        self.assertFalse(self.goal.active)
        executor.assert_called_once_with(call, self.workspace)
        first_judge, last_judge = (self.model.call_args_list[index].kwargs for index in (1, 4))
        self.assertNotIn("tools", first_judge)
        self.assertNotIn("tools", last_judge)
        self.assertNotIn("以前的会话", first_judge["messages"][-1]["content"])
        self.assertIn('exit_code\\": 0', last_judge["messages"][-1]["content"])
        self.assertTrue(any(message.get("content", "").startswith("[Goal 验收反馈]")
                            for message in self.messages if message["role"] == "user"))

    def test_goal_survives_judge_failure_and_request_limit(self):
        self.model.side_effect = [response("已完成"), response("invalid JSON")]
        answer = agent_loop(self.client, "offline", self.messages, self.workspace, goal=self.goal)
        self.assertIn("验收判断失败", answer)
        self.assertEqual(self.goal.state.status, "paused")

        self.model.reset_mock()
        self.goal.command("/goal resume", len(self.messages))
        self.model.side_effect = [response("再次尝试")]
        answer = agent_loop(self.client, "offline", self.messages, self.workspace, max_model_calls=1, goal=self.goal)
        self.assertIn("请求上限", answer)
        self.assertEqual(self.goal.state.status, "paused")
        self.model.assert_called_once()

    def test_goal_pauses_on_denied_tool_without_retrying_batch(self):
        call = SimpleNamespace(id="denied", function=SimpleNamespace(name="run_command", arguments='{"command":"python -m unittest"}'))
        duplicate = SimpleNamespace(id="duplicate", function=call.function)
        executor = Mock(return_value={"status": "permission_denied", "error": "user declined"})
        self.model.return_value = response(calls=(call, duplicate))
        answer = agent_loop(self.client, "offline", self.messages, self.workspace, tool_executor=executor, goal=self.goal)
        self.assertIn("未获授权", answer)
        self.assertEqual(self.goal.state.status, "paused")
        executor.assert_called_once_with(call, self.workspace)
        self.model.assert_called_once()
        self.assertEqual(self.messages[-1]["tool_call_id"], "duplicate")
