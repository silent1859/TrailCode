"""Chapter 13: parallel teammates, shared task claims, and isolated Git worktrees."""

from cron_scheduler import CronScheduler, TOOLS as CRON_TOOLS
import s10_task_system as s10
from s11_background_tasks import BACKGROUND_INSTRUCTION, background_factory
from s12_cron_scheduler import CRON_INSTRUCTION
from team_runtime import TeamRuntime, TOOLS


def main(*, chapter="s13 Agent Teams", team_type=TeamRuntime, mcp_enabled=False, workflow_enabled=False, goal_enabled=False):
    s10.main(
        chapter=chapter, background_factory=background_factory,
        scheduler_type=CronScheduler, scheduler_tools=CRON_TOOLS,
        team_type=team_type, team_tools=TOOLS, mcp_enabled=mcp_enabled, workflow_enabled=workflow_enabled,
        goal_enabled=goal_enabled,
        extra_instruction=BACKGROUND_INSTRUCTION + CRON_INSTRUCTION + (
            "用户同意并行分工后，先创建工作项，再用 queue_team_task 登记允许队友领取的任务，"
            "用 spawn_teammate 启动队友。队友空闲时从队列认领依赖已完成的工作项。"
            "简单修复用 task；可并行且改动独立的任务可以赋予 write，其余使用 read_only。"
            "可写任务在基于当前 Git HEAD 的单独 worktree 运行；写文件和命令逐次由用户通过 /team 确认。"
            "派发后继续独立工作或告诉用户已经派发。结果由程序以 team_result 投递，避免不断轮询。"
            "review 表示 worktree 待集成。复核、集成并在主工作区验证后，才用任务板完成该工作项并解除依赖。"
        ),
    )


if __name__ == "__main__":
    main()
