ALTER TABLE codeagent.web_runs ADD COLUMN kind text NOT NULL DEFAULT 'foreground'
    CHECK (kind IN ('foreground', 'team'));
ALTER TABLE codeagent.web_runs ADD COLUMN team_job_id uuid REFERENCES codeagent.team_jobs(id);
CREATE UNIQUE INDEX web_runs_team_job_idx ON codeagent.web_runs(team_job_id) WHERE team_job_id IS NOT NULL;
CREATE INDEX web_runs_queue_idx ON codeagent.web_runs(session_id, created_at, id)
    WHERE status = 'queued' AND kind = 'foreground';
INSERT INTO codeagent.schema_migrations(version) VALUES (12);
