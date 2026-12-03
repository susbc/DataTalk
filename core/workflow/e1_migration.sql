-- E1 additive migration on the frozen E0 business DDL.
-- Execute only by DDL Migration Role after postgresql-core-ddl.sql.
ALTER TABLE task_approval ADD COLUMN IF NOT EXISTS consumed_at timestamptz;
ALTER TABLE task_approval ADD COLUMN IF NOT EXISTS consumed_run_id text;
ALTER TABLE task_approval
    ADD CONSTRAINT task_approval_consumption_consistent CHECK (
        (consumed_at IS NULL AND consumed_run_id IS NULL)
        OR (consumed_at IS NOT NULL AND consumed_run_id IS NOT NULL AND status = 'approved')
    );
