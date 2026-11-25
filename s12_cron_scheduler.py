"""Chapter 12: run scheduled prompts when the interactive agent is idle."""

from cron_scheduler import CronScheduler, TOOLS
import s10_task_system as s10
from s11_background_tasks import BACKGROUND_INSTRUCTION, background_factory


CRON_INSTRUCTION = (
    "只有用户要求按时间执行时才使用 schedule_cron，cron 使用 CLI 主机本地时区。"
    "默认一次性且只在当前会话有效。用户明确要求重复或跨重启保留时，设置 recurring 或 durable，"
    "创建前还会要求用户确认。重复任务七天后到期。定时回合只可用 glob、grep 和 read_file。"
    "可用 list_crons 查看任务，用 cancel_cron 取消未开始的运行和未来触发。"
)


if __name__ == "__main__":
    s10.main(
        chapter="s12 Cron Scheduler", background_factory=background_factory,
        scheduler_type=CronScheduler, scheduler_tools=TOOLS,
        extra_instruction=BACKGROUND_INSTRUCTION + CRON_INSTRUCTION,
    )
