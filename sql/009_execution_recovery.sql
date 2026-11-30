CREATE TABLE codeagent.session_checkpoints (
    session_id uuid PRIMARY KEY REFERENCES codeagent.sessions(id),
    state jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE codeagent.tool_executions ADD COLUMN result jsonb;
ALTER TABLE codeagent.tool_executions ADD COLUMN result_state text NOT NULL DEFAULT 'disabled';
ALTER TABLE codeagent.tool_executions ADD COLUMN file_evidence jsonb;
ALTER TABLE codeagent.tool_executions ADD COLUMN workdir text;
ALTER TABLE codeagent.tool_executions ADD COLUMN workspace_fingerprint text;
ALTER TABLE codeagent.tool_executions ADD COLUMN code_changed boolean;
CREATE TABLE codeagent.run_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES codeagent.tasks(id),
    kind text NOT NULL,
    data jsonb,
    content_state text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX run_events_task_idx ON codeagent.run_events(task_id, id);
ALTER TABLE codeagent.team_jobs ADD COLUMN attempt integer NOT NULL DEFAULT 1;
ALTER TABLE codeagent.team_jobs ADD COLUMN retry_of uuid REFERENCES codeagent.team_jobs(id);
CREATE UNIQUE INDEX team_jobs_retry_idx ON codeagent.team_jobs(retry_of) WHERE retry_of IS NOT NULL;
ALTER TABLE codeagent.team_jobs ADD COLUMN cleanup_status text NOT NULL DEFAULT 'retained';
ALTER TABLE codeagent.team_jobs ADD COLUMN integration_commit text;
ALTER TABLE codeagent.team_jobs ADD COLUMN cleaned_at timestamptz;
INSERT INTO codeagent.schema_migrations(version) VALUES (9);
