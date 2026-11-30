ALTER TABLE codeagent.team_jobs ADD COLUMN execution_closed_at timestamptz;
ALTER TABLE codeagent.team_jobs ADD COLUMN processes_verified boolean NOT NULL DEFAULT false;
ALTER TABLE codeagent.team_jobs ADD COLUMN cleanup_reason text;

ALTER TABLE codeagent.context_summary_changes DROP CONSTRAINT context_summary_changes_action_check;
DO $$ DECLARE constraint_name text; BEGIN
    FOR constraint_name IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'codeagent.context_summary_changes'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%evidence_ref%' AND pg_get_constraintdef(oid) LIKE '%action%'
    LOOP
        EXECUTE format('ALTER TABLE codeagent.context_summary_changes DROP CONSTRAINT %I', constraint_name);
    END LOOP;
END $$;
ALTER TABLE codeagent.context_summary_changes ADD CHECK (action IN ('correct', 'mark_unverified', 'append'));
ALTER TABLE codeagent.context_summary_changes ADD CHECK ((evidence_ref IS NOT NULL) = (action IN ('correct', 'append')));
INSERT INTO codeagent.schema_migrations(version) VALUES (13);
