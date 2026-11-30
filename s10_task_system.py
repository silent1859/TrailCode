"""Chapter 10: persistent workspace tasks, dependencies, and owners in PostgreSQL."""

import s09_memory as s09
from task_board import TOOLS, TaskBoard


def main(*, chapter="s10 Task System", background_factory=None, extra_instruction="", scheduler_type=None,
         scheduler_tools=(), team_type=None, team_tools=(), mcp_enabled=False, workflow_enabled=False, goal_enabled=False):
    s09.main(
        chapter=chapter, task_board_type=TaskBoard, task_tools=TOOLS, background_factory=background_factory,
        scheduler_type=scheduler_type, scheduler_tools=scheduler_tools,
        team_type=team_type, team_tools=team_tools, mcp_enabled=mcp_enabled, workflow_enabled=workflow_enabled,
        goal_enabled=goal_enabled,
        task_instruction=(
            "对于需要跨会话跟踪、有依赖或用户要求登记的工作，使用持久任务工具。"
            "TodoWrite 是当前任务的临时清单。先创建前置任务，再把程序返回的任务 ID 填入 blockedBy。"
            "开始业务任务前查看并认领可执行的任务，跨会话可用 list_tasks 或 get_task 恢复状态。"
            "依据实际结果完成任务。需要运行特定验证命令时，创建任务时填写 verification_command；"
            "认领后按权限规则执行该命令，把成功结果中的 execution_id 作为 verification_id。"
            "验证未执行、被拒绝或失败时保留任务为进行中。完成任务后查看新解锁的下游任务。"
            + extra_instruction
        ),
    )


if __name__ == "__main__":
    main()
