CREATE TABLE IF NOT EXISTS codeagent.subagent_delegations (
    parent_execution_id uuid PRIMARY KEY REFERENCES codeagent.tool_executions(id),
    child_session_id uuid NOT NULL,
    child_context_id uuid NOT NULL UNIQUE,
    child_task_id uuid NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (child_context_id, child_session_id) REFERENCES codeagent.agent_contexts(id, session_id),
    FOREIGN KEY (child_task_id, child_session_id) REFERENCES codeagent.tasks(id, session_id)
);

INSERT INTO codeagent.schema_migrations (version) VALUES (6) ON CONFLICT (version) DO NOTHING;
