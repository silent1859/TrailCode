"""Persist cron definitions and claim due runs atomically in PostgreSQL."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from uuid import UUID, uuid4


RECURRING_TTL = timedelta(days=7)
RUN_TIMEOUT = timedelta(minutes=10)
CRON_FIELDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))
OWNED = "j.workspace_id = %s AND j.actor_id = %s AND (j.scope_session_id IS NULL OR j.scope_session_id = %s)"


def parse_cron(expression):
    if not isinstance(expression, str) or len(expression) > 120:
        raise ValueError("Cron must be a string of at most 120 characters")
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("Cron needs five fields: minute hour day-of-month month day-of-week")
    parsed = []
    for field, (low, high) in zip(fields, CRON_FIELDS):
        values = set()
        for term in field.split(","):
            match = re.fullmatch(r"(\*|[0-9]+)(?:([/-])([0-9]+))?", term)
            if match is None:
                raise ValueError(f"Invalid cron field: {field}")
            first, operator, last = match.groups()
            if first == "*" and operator in (None, "/"):
                step = 1 if last is None else int(last)
                if step == 0:
                    raise ValueError("Cron steps must be positive")
                values.update(value for value in range(low, high + 1) if value % step == 0)
                continue
            if first != "*" and operator in (None, "-"):
                start, end = int(first), int(last or first)
                if low <= start <= end <= high:
                    values.update(range(start, end + 1))
                    continue
            raise ValueError(f"Invalid cron field: {field} (expected values in {low}–{high})")
        parsed.append(values)
    return fields, parsed


def cron_matches(expression, time):
    fields, (minutes, hours, days, months, weekdays) = parse_cron(expression)
    if time.minute not in minutes or time.hour not in hours or time.month not in months:
        return False
    day_match = time.day in days
    weekday_match = (time.weekday() + 1) % 7 in weekdays
    if fields[2] == "*":
        return weekday_match
    if fields[4] == "*":
        return day_match
    return day_match or weekday_match


@dataclass(frozen=True)
class CronRun:
    id: UUID
    job_id: UUID
    due_at: datetime
    prompt: str | None
    recurring: bool


class CronStore:
    def __init__(self, db, workspace_id, actor_id, session_id):
        self.db = db
        self.scope = (workspace_id, actor_id, session_id)

    def create(self, job_id, expression, prompt, recurring, durable, now):
        workspace_id, actor_id, session_id = self.scope
        expires = now + RECURRING_TTL if recurring else None
        self.db.execute(
            """INSERT INTO codeagent.cron_jobs
               (id, workspace_id, actor_id, scope_session_id, cron, prompt, recurring, expires_at, created_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (job_id, workspace_id, actor_id, None if durable else session_id, expression,
             prompt if durable else None, recurring, expires, now),
        )
        return expires

    def list(self):
        return self.db.execute(
            f"""SELECT j.id, j.cron, j.prompt, j.recurring, j.expires_at, j.status,
                       (SELECT r.status FROM codeagent.cron_runs r WHERE r.job_id = j.id
                        ORDER BY r.due_at DESC LIMIT 1)
                FROM codeagent.cron_jobs j WHERE {OWNED}
                  AND (j.status = 'active' OR EXISTS (SELECT 1 FROM codeagent.cron_runs r
                        WHERE r.job_id = j.id AND r.status IN ('queued', 'running')))
                ORDER BY j.created_at, j.id""", self.scope,
        ).fetchall()

    def cancel(self, job_id):
        with self.db.transaction():
            job = self.db.execute(
                f"""UPDATE codeagent.cron_jobs j SET status = 'cancelled' WHERE {OWNED} AND j.id = %s
                    AND (j.status = 'active' OR EXISTS (SELECT 1 FROM codeagent.cron_runs r
                         WHERE r.job_id = j.id AND r.status IN ('queued', 'running'))) RETURNING j.id""",
                (*self.scope, job_id),
            ).fetchone()
            if job is None:
                return None
            self.db.execute(
                """UPDATE codeagent.cron_runs SET status = 'cancelled', ended_at = now()
                   WHERE job_id = %s AND status = 'queued'""", (job_id,),
            )
            return self.db.execute(
                "SELECT EXISTS (SELECT 1 FROM codeagent.cron_runs WHERE job_id = %s AND status = 'running')", (job_id,),
            ).fetchone()[0]

    def enqueue(self, now):
        due = now.replace(second=0, microsecond=0)
        with self.db.transaction():
            self.db.execute(
                f"""UPDATE codeagent.cron_jobs j SET status = 'expired' WHERE {OWNED}
                    AND j.status = 'active' AND j.expires_at <= %s""", (*self.scope, now),
            )
            self.db.execute(
                f"""UPDATE codeagent.cron_runs r SET status = 'failed', ended_at = now()
                    FROM codeagent.cron_jobs j WHERE r.job_id = j.id AND {OWNED}
                      AND r.status = 'running' AND r.started_at <= %s""", (*self.scope, now - RUN_TIMEOUT),
            )
            jobs = self.db.execute(
                f"""SELECT j.id, j.cron, j.recurring FROM codeagent.cron_jobs j WHERE {OWNED}
                    AND j.status = 'active' AND j.created_at <= %s FOR UPDATE SKIP LOCKED""", (*self.scope, now),
            ).fetchall()
            for job_id, expression, recurring in jobs:
                if not cron_matches(expression, now):
                    continue
                self.db.execute(
                    """INSERT INTO codeagent.cron_runs (id, job_id, due_at) VALUES (%s, %s, %s)
                       ON CONFLICT (job_id, due_at) DO NOTHING""", (uuid4(), job_id, due),
                )
                if not recurring:
                    self.db.execute("UPDATE codeagent.cron_jobs SET status = 'fired' WHERE id = %s", (job_id,))

    def claim(self):
        row = self.db.execute(
            f"""WITH ready AS (
                    SELECT r.id, j.prompt, j.recurring FROM codeagent.cron_runs r JOIN codeagent.cron_jobs j ON j.id = r.job_id
                    WHERE {OWNED} AND r.status = 'queued' AND j.status <> 'cancelled'
                    ORDER BY r.due_at, r.id LIMIT 1 FOR UPDATE OF r SKIP LOCKED
                )
                UPDATE codeagent.cron_runs r SET status = 'running', started_at = now() FROM ready
                WHERE r.id = ready.id RETURNING r.id, r.job_id, r.due_at, ready.prompt, ready.recurring""", self.scope,
        ).fetchone()
        return CronRun(*row) if row is not None else None

    def attach_task(self, run_id, task_id):
        self.db.execute("UPDATE codeagent.cron_runs SET task_id = %s WHERE id = %s AND status = 'running'",
                        (task_id, run_id))

    def finish(self, run_id, status):
        self.db.execute(
            """UPDATE codeagent.cron_runs SET status = %s, ended_at = now()
               WHERE id = %s AND status = 'running'""", (status, run_id),
        )

    def close_session(self):
        with self.db.transaction():
            self.db.execute(
                """UPDATE codeagent.cron_jobs j SET status = 'cancelled' WHERE j.scope_session_id = %s
                   AND (j.status = 'active' OR EXISTS (SELECT 1 FROM codeagent.cron_runs r
                        WHERE r.job_id = j.id AND r.status = 'queued'))""", (self.scope[2],),
            )
            self.db.execute(
                """UPDATE codeagent.cron_runs r SET status = 'cancelled', ended_at = now()
                   FROM codeagent.cron_jobs j WHERE r.job_id = j.id AND j.scope_session_id = %s
                     AND r.status = 'queued'""", (self.scope[2],),
            )
