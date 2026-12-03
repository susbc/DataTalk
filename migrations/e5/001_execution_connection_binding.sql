-- E5.0 additive migration. Apply after the E0 and E1 migrations as the Migration Role.
ALTER TABLE task_run ADD COLUMN IF NOT EXISTS execution_context jsonb;
ALTER TABLE task_approval ADD COLUMN IF NOT EXISTS connection_binding jsonb;

-- NULL remains valid for existing records. The managed SQL flow rejects unbound
-- contexts and approvals at runtime instead of retroactively authorizing them.
