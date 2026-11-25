"""Chapter 11: keep approved long commands running while the CLI handles other work."""

import os

from background_jobs import BackgroundJobs
from postgres_store import DatabaseError
import s10_task_system as s10


BACKGROUND_INSTRUCTION = (
    "预计耗时的命令可显式指定 run_in_background=true，命令仍需用户确认。"
    "收到 running 和 job_id 时只代表作业已提交。可以继续独立工作，依赖该结果的操作需要等待。"
    "后台完成会以 event=background_completed 的程序记录送达；用其真实状态和 execution_id 作验证依据。"
    "如果只剩等待，可以告知用户作业仍在运行，由用户通过 /background 查看或 /stop <job_id> 停止。"
)


def background_factory(journal, dsn):
    try:
        limit = int(os.environ.get("CODEAGENT_MAX_BACKGROUND_JOBS", "8"))
        timeout = int(os.environ.get("CODEAGENT_BACKGROUND_TIMEOUT", "120"))
    except ValueError:
        raise DatabaseError("后台作业上限和超时必须是整数。") from None
    if not 1 <= limit <= 32 or not 1 <= timeout <= 600:
        raise DatabaseError("后台作业上限须为 1–32，超时须为 1–600 秒。")
    return BackgroundJobs(journal, dsn, limit=limit, timeout=timeout)


if __name__ == "__main__":
    s10.main(
        chapter="s11 Background Tasks", background_factory=background_factory,
        extra_instruction=BACKGROUND_INSTRUCTION,
    )
