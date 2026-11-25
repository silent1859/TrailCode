ALTER TABLE codeagent.tool_executions
    ADD COLUMN IF NOT EXISTS background_job_id text,
    ADD COLUMN IF NOT EXISTS background_status text,
    ADD COLUMN IF NOT EXISTS background_result jsonb,
    ADD COLUMN IF NOT EXISTS background_content_state text;

INSERT INTO codeagent.schema_migrations (version) VALUES (3) ON CONFLICT (version) DO NOTHING;
