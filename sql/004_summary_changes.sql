CREATE TABLE IF NOT EXISTS codeagent.context_summary_changes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    context_id uuid NOT NULL,
    through_seq bigint NOT NULL,
    session_id uuid NOT NULL,
    task_id uuid NOT NULL,
    item_id text NOT NULL,
    action text NOT NULL CHECK (action IN ('correct', 'mark_unverified')),
    evidence_ref text REFERENCES codeagent.context_messages(ref_id),
    content jsonb,
    content_state text NOT NULL CHECK (content_state IN ('stored', 'disabled', 'redacted', 'oversized')),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (context_id, through_seq) REFERENCES codeagent.context_summaries(context_id, through_seq),
    FOREIGN KEY (context_id, session_id) REFERENCES codeagent.agent_contexts(id, session_id),
    FOREIGN KEY (task_id, session_id) REFERENCES codeagent.tasks(id, session_id),
    CHECK ((evidence_ref IS NOT NULL) = (action = 'correct')),
    CHECK ((content IS NOT NULL) = (content_state = 'stored'))
);

INSERT INTO codeagent.schema_migrations (version) VALUES (4) ON CONFLICT (version) DO NOTHING;
