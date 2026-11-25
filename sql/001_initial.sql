CREATE SCHEMA IF NOT EXISTS codeagent;

CREATE TABLE IF NOT EXISTS codeagent.schema_migrations (
    version integer PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS codeagent.workspaces (
    id uuid PRIMARY KEY,
    organization_key text NOT NULL,
    workspace_key text NOT NULL,
    label text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (organization_key, workspace_key)
);

CREATE TABLE IF NOT EXISTS codeagent.workspace_actors (
    workspace_id uuid NOT NULL REFERENCES codeagent.workspaces(id),
    actor_id text NOT NULL,
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, actor_id)
);

CREATE TABLE IF NOT EXISTS codeagent.sessions (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL,
    actor_id text NOT NULL,
    model text NOT NULL,
    retain_content boolean NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    FOREIGN KEY (workspace_id, actor_id) REFERENCES codeagent.workspace_actors(workspace_id, actor_id)
);

CREATE TABLE IF NOT EXISTS codeagent.tasks (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES codeagent.sessions(id),
    turn_number integer NOT NULL CHECK (turn_number > 0),
    request_text text,
    status text NOT NULL CHECK (status IN ('running', 'responded', 'incomplete', 'interrupted', 'failed')),
    model_calls integer NOT NULL DEFAULT 0 CHECK (model_calls >= 0),
    started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    UNIQUE (session_id, turn_number),
    UNIQUE (id, session_id)
);

CREATE TABLE IF NOT EXISTS codeagent.agent_contexts (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL UNIQUE REFERENCES codeagent.sessions(id),
    summary_through_seq bigint NOT NULL DEFAULT 0 CHECK (summary_through_seq >= 0),
    UNIQUE (id, session_id)
);

CREATE TABLE IF NOT EXISTS codeagent.context_messages (
    context_id uuid NOT NULL,
    session_id uuid NOT NULL,
    task_id uuid NOT NULL,
    seq bigint NOT NULL CHECK (seq > 0),
    ref_id text NOT NULL UNIQUE,
    role text NOT NULL CHECK (role IN ('system', 'user', 'assistant', 'tool')),
    tool_call_id text,
    content jsonb,
    content_state text NOT NULL CHECK (content_state IN ('stored', 'disabled', 'redacted', 'oversized')),
    authored_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (context_id, seq),
    FOREIGN KEY (context_id, session_id) REFERENCES codeagent.agent_contexts(id, session_id),
    FOREIGN KEY (task_id, session_id) REFERENCES codeagent.tasks(id, session_id),
    CHECK ((content IS NOT NULL) = (content_state = 'stored'))
);

CREATE INDEX IF NOT EXISTS context_messages_task_idx ON codeagent.context_messages (task_id, seq);

CREATE TABLE IF NOT EXISTS codeagent.context_summaries (
    context_id uuid NOT NULL,
    session_id uuid NOT NULL,
    task_id uuid NOT NULL,
    through_seq bigint NOT NULL CHECK (through_seq > 0),
    source_refs text[] NOT NULL,
    content jsonb,
    content_state text NOT NULL CHECK (content_state IN ('stored', 'disabled', 'redacted', 'oversized')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (context_id, through_seq),
    FOREIGN KEY (context_id, session_id) REFERENCES codeagent.agent_contexts(id, session_id),
    FOREIGN KEY (task_id, session_id) REFERENCES codeagent.tasks(id, session_id),
    FOREIGN KEY (context_id, through_seq) REFERENCES codeagent.context_messages(context_id, seq),
    CHECK ((content IS NOT NULL) = (content_state = 'stored'))
);

CREATE TABLE IF NOT EXISTS codeagent.tool_executions (
    id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES codeagent.tasks(id),
    tool_call_id text NOT NULL,
    tool_name text NOT NULL,
    arguments jsonb,
    approval_required boolean NOT NULL,
    approval_status text NOT NULL CHECK (approval_status IN ('pending', 'not_required', 'approved', 'denied', 'blocked')),
    approver_id text,
    execution_status text NOT NULL CHECK (execution_status IN ('requested', 'not_executed', 'started', 'succeeded', 'failed', 'interrupted')),
    exit_code bigint,
    result_ref text REFERENCES codeagent.context_messages(ref_id),
    requested_at timestamptz NOT NULL DEFAULT now(),
    decided_at timestamptz,
    started_at timestamptz,
    finished_at timestamptz
);

CREATE INDEX IF NOT EXISTS tool_executions_task_idx ON codeagent.tool_executions (task_id, tool_call_id);

CREATE TABLE IF NOT EXISTS codeagent.project_memories (
    workspace_id uuid NOT NULL REFERENCES codeagent.workspaces(id),
    name text NOT NULL,
    type text NOT NULL CHECK (type IN ('user', 'feedback', 'project', 'reference')),
    description text NOT NULL,
    body text NOT NULL,
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, name),
    FOREIGN KEY (workspace_id, updated_by) REFERENCES codeagent.workspace_actors(workspace_id, actor_id)
);

CREATE TABLE IF NOT EXISTS codeagent.memory_backups (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES codeagent.workspaces(id),
    records jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS memory_backups_workspace_idx ON codeagent.memory_backups (workspace_id, id DESC);

INSERT INTO codeagent.schema_migrations (version) VALUES (1) ON CONFLICT (version) DO NOTHING;
