CREATE TABLE codeagent.team_checks (
    execution_id uuid PRIMARY KEY REFERENCES codeagent.tool_executions(id),
    job_id uuid NOT NULL REFERENCES codeagent.team_jobs(id),
    workspace_id uuid NOT NULL,
    work_item_id uuid NOT NULL,
    lead_session_id uuid NOT NULL REFERENCES codeagent.sessions(id),
    command_sha256 text NOT NULL,
    fingerprint text NOT NULL,
    passed boolean NOT NULL,
    resolved_by uuid REFERENCES codeagent.tool_executions(id),
    FOREIGN KEY(workspace_id, work_item_id) REFERENCES codeagent.work_items(workspace_id, id)
);
CREATE INDEX team_checks_compare_idx ON codeagent.team_checks(lead_session_id, command_sha256, fingerprint);
INSERT INTO codeagent.schema_migrations(version) VALUES (11);
