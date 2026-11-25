CREATE TABLE IF NOT EXISTS codeagent.cron_jobs (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL,
    actor_id text NOT NULL,
    scope_session_id uuid REFERENCES codeagent.sessions(id),
    cron text NOT NULL,
    prompt text,
    recurring boolean NOT NULL,
    expires_at timestamptz,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'fired', 'cancelled', 'expired')),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, actor_id) REFERENCES codeagent.workspace_actors(workspace_id, actor_id),
    CHECK ((scope_session_id IS NULL) = (prompt IS NOT NULL)),
    CHECK (recurring = (expires_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS codeagent.cron_runs (
    id uuid PRIMARY KEY,
    job_id uuid NOT NULL REFERENCES codeagent.cron_jobs(id),
    due_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    started_at timestamptz,
    ended_at timestamptz,
    task_id uuid REFERENCES codeagent.tasks(id),
    UNIQUE (job_id, due_at)
);

CREATE INDEX IF NOT EXISTS cron_jobs_owner_idx ON codeagent.cron_jobs (workspace_id, actor_id, scope_session_id);
CREATE INDEX IF NOT EXISTS cron_runs_queue_idx ON codeagent.cron_runs (due_at, id) WHERE status = 'queued';

INSERT INTO codeagent.schema_migrations (version) VALUES (5) ON CONFLICT (version) DO NOTHING;
