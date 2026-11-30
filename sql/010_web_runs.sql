CREATE TABLE codeagent.web_runs (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES codeagent.sessions(id),
    request_id text NOT NULL,
    request_hash text NOT NULL,
    message text NOT NULL,
    status text NOT NULL DEFAULT 'queued',
    cancel_requested boolean NOT NULL DEFAULT false,
    event_seq bigint NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(session_id, request_id)
);
CREATE TABLE codeagent.web_events (
    run_id uuid NOT NULL REFERENCES codeagent.web_runs(id),
    seq bigint NOT NULL,
    data jsonb NOT NULL,
    PRIMARY KEY(run_id, seq)
);
CREATE TABLE codeagent.web_approvals (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES codeagent.web_runs(id),
    tool text NOT NULL,
    arguments jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending',
    created_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO codeagent.schema_migrations(version) VALUES (10);
