ALTER TABLE codeagent.tool_executions ADD COLUMN IF NOT EXISTS command_sha256 text;

CREATE TABLE IF NOT EXISTS codeagent.work_items (
    workspace_id uuid NOT NULL REFERENCES codeagent.workspaces(id),
    id uuid NOT NULL,
    subject text NOT NULL CHECK (length(subject) BETWEEN 1 AND 200),
    description text NOT NULL DEFAULT '' CHECK (length(description) <= 4000),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'in_progress', 'completed')),
    created_by text NOT NULL,
    owner_id text,
    verification_command text,
    verification_execution_id uuid REFERENCES codeagent.tool_executions(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    claimed_at timestamptz,
    completed_at timestamptz,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, created_by) REFERENCES codeagent.workspace_actors(workspace_id, actor_id),
    FOREIGN KEY (workspace_id, owner_id) REFERENCES codeagent.workspace_actors(workspace_id, actor_id),
    CHECK ((status = 'pending') = (owner_id IS NULL)),
    CHECK ((status = 'pending') = (claimed_at IS NULL)),
    CHECK ((status = 'completed') = (completed_at IS NOT NULL)),
    CHECK (status = 'completed' OR verification_execution_id IS NULL),
    CHECK (status <> 'completed' OR verification_command IS NULL OR verification_execution_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS work_items_workspace_created_idx ON codeagent.work_items (workspace_id, created_at, id);

CREATE TABLE IF NOT EXISTS codeagent.work_item_dependencies (
    workspace_id uuid NOT NULL,
    work_item_id uuid NOT NULL,
    prerequisite_id uuid NOT NULL,
    PRIMARY KEY (workspace_id, work_item_id, prerequisite_id),
    FOREIGN KEY (workspace_id, work_item_id) REFERENCES codeagent.work_items(workspace_id, id),
    FOREIGN KEY (workspace_id, prerequisite_id) REFERENCES codeagent.work_items(workspace_id, id),
    CHECK (work_item_id <> prerequisite_id)
);

CREATE INDEX IF NOT EXISTS work_item_dependencies_prerequisite_idx
    ON codeagent.work_item_dependencies (workspace_id, prerequisite_id, work_item_id);

INSERT INTO codeagent.schema_migrations (version) VALUES (2) ON CONFLICT (version) DO NOTHING;
