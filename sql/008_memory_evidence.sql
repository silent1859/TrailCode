ALTER TABLE codeagent.project_memories
    ADD COLUMN IF NOT EXISTS revision bigint NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS evidence jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS review_state text NOT NULL DEFAULT 'unverified'
        CHECK (review_state IN ('unverified', 'supported', 'pending', 'stale')),
    ADD COLUMN IF NOT EXISTS review_reason text,
    ADD COLUMN IF NOT EXISTS review_ref text REFERENCES codeagent.context_messages(ref_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS review_requested_at timestamptz,
    ADD COLUMN IF NOT EXISTS review_token uuid,
    ADD COLUMN IF NOT EXISTS review_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS review_lease_until timestamptz;

CREATE INDEX IF NOT EXISTS project_memories_review_idx
    ON codeagent.project_memories (workspace_id, updated_by, review_requested_at) WHERE review_state = 'pending';

CREATE TABLE IF NOT EXISTS codeagent.memory_reviews (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id uuid NOT NULL,
    name text NOT NULL,
    revision bigint NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('keep', 'revise', 'stale')),
    completed_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, name) REFERENCES codeagent.project_memories(workspace_id, name) ON DELETE CASCADE
);

INSERT INTO codeagent.schema_migrations (version) VALUES (8) ON CONFLICT (version) DO NOTHING;
