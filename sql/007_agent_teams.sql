CREATE TABLE IF NOT EXISTS codeagent.team_workers (
    id uuid PRIMARY KEY,
    lead_session_id uuid NOT NULL REFERENCES codeagent.sessions(id),
    name text NOT NULL,
    status text NOT NULL CHECK (status IN ('idle', 'working', 'stopped')),
    UNIQUE (id, lead_session_id)
);

CREATE TABLE IF NOT EXISTS codeagent.team_jobs (
    id uuid PRIMARY KEY,
    lead_session_id uuid NOT NULL REFERENCES codeagent.sessions(id),
    workspace_id uuid NOT NULL,
    work_item_id uuid NOT NULL,
    access text NOT NULL CHECK (access IN ('read_only', 'write')),
    worker_id uuid,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'review', 'failed', 'cancelled')),
    worktree_path text,
    branch text,
    audit_task_id uuid REFERENCES codeagent.tasks(id),
    context_id uuid REFERENCES codeagent.agent_contexts(id),
    content jsonb,
    content_state text NOT NULL DEFAULT 'disabled' CHECK (content_state IN ('stored', 'disabled', 'redacted', 'oversized')),
    created_at timestamptz NOT NULL DEFAULT now(),
    lease_until timestamptz NOT NULL DEFAULT now() + interval '90 seconds',
    ended_at timestamptz,
    delivered_at timestamptz,
    FOREIGN KEY (workspace_id, work_item_id) REFERENCES codeagent.work_items(workspace_id, id),
    FOREIGN KEY (worker_id, lead_session_id) REFERENCES codeagent.team_workers(id, lead_session_id),
    CHECK ((content IS NOT NULL) = (content_state = 'stored'))
);

CREATE UNIQUE INDEX IF NOT EXISTS team_jobs_reservation_idx ON codeagent.team_jobs (workspace_id, work_item_id)
    WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS team_jobs_session_idx ON codeagent.team_jobs (lead_session_id, status, created_at);

INSERT INTO codeagent.schema_migrations (version) VALUES (7) ON CONFLICT (version) DO NOTHING;
