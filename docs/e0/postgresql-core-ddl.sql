-- DataTalk E0 core PostgreSQL DDL draft.
-- Execute in an empty, explicitly selected schema. No LangGraph internal tables are defined here.
-- tenant_id must come from verified server-side identity; thread_id is globally unique.

CREATE TABLE conversation (
    conversation_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    title text NOT NULL DEFAULT '新会话',
    database_connection_id text,
    summary text NOT NULL DEFAULT '',
    facts jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(facts) = 'array'),
    message_count bigint NOT NULL DEFAULT 0 CHECK (message_count >= 0),
    row_version bigint NOT NULL DEFAULT 1 CHECK (row_version > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz,
    UNIQUE (tenant_id, conversation_id),
    CHECK (updated_at >= created_at)
);

CREATE TABLE conversation_context (
    conversation_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
    state jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(state) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, conversation_id)
        REFERENCES conversation (tenant_id, conversation_id) ON DELETE CASCADE,
    UNIQUE (tenant_id, conversation_id),
    CHECK (updated_at >= created_at)
);

CREATE TABLE conversation_message (
    message_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    conversation_id text NOT NULL,
    sequence_no bigint NOT NULL CHECK (sequence_no > 0),
    role text NOT NULL CHECK (role IN ('user', 'assistant', 'system', 'tool')),
    content text NOT NULL DEFAULT '',
    sql_text text,
    status text,
    error jsonb,
    thinking text,
    row_count bigint CHECK (row_count IS NULL OR row_count >= 0),
    duration_ms bigint CHECK (duration_ms IS NULL OR duration_ms >= 0),
    feedback smallint CHECK (feedback IS NULL OR feedback IN (-1, 0, 1)),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, conversation_id)
        REFERENCES conversation (tenant_id, conversation_id) ON DELETE CASCADE,
    UNIQUE (tenant_id, conversation_id, sequence_no),
    UNIQUE (tenant_id, message_id)
);

CREATE TABLE workflow_thread (
    thread_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    conversation_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz,
    FOREIGN KEY (tenant_id, conversation_id)
        REFERENCES conversation (tenant_id, conversation_id) ON DELETE RESTRICT,
    UNIQUE (tenant_id, thread_id),
    UNIQUE (tenant_id, conversation_id, thread_id),
    CHECK (updated_at >= created_at)
);

CREATE TABLE business_task (
    task_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    conversation_id text NOT NULL,
    thread_id text NOT NULL,
    request_id text NOT NULL,
    task_type text NOT NULL CHECK (task_type IN ('metadata_qa', 'sql_generate', 'sql_optimize', 'sql_convert', 'general_chat')),
    intent text NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'waiting_for_input', 'completed', 'failed', 'canceled', 'rejected', 'unknown')),
    idempotency_key text NOT NULL,
    input_payload jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(input_payload) = 'object'),
    row_version bigint NOT NULL DEFAULT 1 CHECK (row_version > 0),
    deadline_at timestamptz,
    started_at timestamptz,
    finished_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, conversation_id)
        REFERENCES conversation (tenant_id, conversation_id) ON DELETE RESTRICT,
    FOREIGN KEY (tenant_id, thread_id)
        REFERENCES workflow_thread (tenant_id, thread_id) ON DELETE RESTRICT,
    UNIQUE (tenant_id, task_id),
    UNIQUE (tenant_id, request_id),
    UNIQUE (tenant_id, task_type, idempotency_key),
    CHECK (updated_at >= created_at),
    CHECK (finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at)
);

CREATE TABLE task_run (
    run_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    task_id text NOT NULL,
    thread_id text NOT NULL,
    attempt_no integer NOT NULL CHECK (attempt_no > 0),
    status text NOT NULL CHECK (status IN ('queued', 'running', 'waiting_for_input', 'completed', 'failed', 'canceled', 'unknown')),
    checkpoint_namespace text NOT NULL DEFAULT '',
    latest_checkpoint_id text,
    started_at timestamptz,
    finished_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, task_id)
        REFERENCES business_task (tenant_id, task_id) ON DELETE RESTRICT,
    FOREIGN KEY (tenant_id, thread_id)
        REFERENCES workflow_thread (tenant_id, thread_id) ON DELETE RESTRICT,
    UNIQUE (tenant_id, run_id),
    UNIQUE (tenant_id, run_id, task_id),
    UNIQUE (tenant_id, task_id, attempt_no),
    CHECK (updated_at >= created_at),
    CHECK (finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at)
);

CREATE TABLE task_approval (
    approval_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    task_id text NOT NULL,
    run_id text NOT NULL,
    action_type text NOT NULL CHECK (action_type IN ('sql_execute', 'external_side_effect', 'privileged_tool')),
    status text NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'canceled')),
    requested_by text NOT NULL,
    decided_by text,
    request_payload_sha256 text NOT NULL CHECK (request_payload_sha256 ~ '^[0-9a-f]{64}$'),
    decision_reason text,
    requested_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    decided_at timestamptz,
    FOREIGN KEY (tenant_id, run_id, task_id)
        REFERENCES task_run (tenant_id, run_id, task_id) ON DELETE RESTRICT,
    UNIQUE (tenant_id, approval_id),
    CHECK (expires_at > requested_at),
    CHECK ((status = 'pending' AND decided_at IS NULL AND decided_by IS NULL)
        OR (status IN ('approved', 'rejected') AND decided_at IS NOT NULL AND decided_by IS NOT NULL)
        OR (status IN ('expired', 'canceled')))
);

CREATE UNIQUE INDEX task_approval_one_pending_idx
    ON task_approval (tenant_id, task_id, action_type)
    WHERE status = 'pending';

CREATE TABLE idempotency_record (
    tenant_id text NOT NULL,
    operation text NOT NULL,
    idempotency_key text NOT NULL,
    task_id text NOT NULL,
    request_payload_sha256 text NOT NULL CHECK (request_payload_sha256 ~ '^[0-9a-f]{64}$'),
    state text NOT NULL CHECK (state IN ('reserved', 'succeeded', 'unknown', 'failed_retryable')),
    external_operation_id text,
    response_artifact_id text,
    result_sha256 text CHECK (result_sha256 IS NULL OR result_sha256 ~ '^[0-9a-f]{64}$'),
    lease_expires_at timestamptz,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, operation, idempotency_key),
    FOREIGN KEY (tenant_id, task_id)
        REFERENCES business_task (tenant_id, task_id) ON DELETE RESTRICT,
    CHECK (expires_at > created_at),
    CHECK (updated_at >= created_at),
    CHECK (state <> 'succeeded' OR external_operation_id IS NOT NULL)
);

CREATE TABLE artifact_ref (
    artifact_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    task_id text NOT NULL,
    run_id text,
    artifact_type text NOT NULL,
    uri text NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    content_type text,
    schema_version text NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    FOREIGN KEY (tenant_id, task_id)
        REFERENCES business_task (tenant_id, task_id) ON DELETE RESTRICT,
    FOREIGN KEY (tenant_id, run_id, task_id)
        REFERENCES task_run (tenant_id, run_id, task_id) ON DELETE RESTRICT,
    UNIQUE (tenant_id, artifact_id),
    UNIQUE (tenant_id, uri, sha256),
    CHECK (expires_at IS NULL OR expires_at > created_at)
);

CREATE TABLE audit_event_index (
    event_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    event_type text NOT NULL,
    aggregate_type text NOT NULL,
    aggregate_id text NOT NULL,
    aggregate_version bigint NOT NULL CHECK (aggregate_version > 0),
    actor_id text NOT NULL,
    trace_id text NOT NULL,
    occurred_at timestamptz NOT NULL,
    payload_sha256 text NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, event_id),
    UNIQUE (tenant_id, aggregate_type, aggregate_id, aggregate_version, event_type)
);

CREATE TABLE remote_agent_registry (
    tenant_id text NOT NULL,
    agent_id text NOT NULL,
    agent_version text NOT NULL,
    endpoint text NOT NULL,
    agent_card_url text NOT NULL,
    agent_card_sha256 text NOT NULL CHECK (agent_card_sha256 ~ '^[0-9a-f]{64}$'),
    capabilities jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(capabilities) = 'array'),
    status text NOT NULL CHECK (status IN ('active', 'disabled', 'draining')),
    registered_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, agent_id, agent_version),
    CHECK (updated_at >= registered_at)
);

CREATE INDEX conversation_tenant_updated_idx ON conversation (tenant_id, updated_at DESC);
CREATE INDEX conversation_message_tenant_conversation_idx
    ON conversation_message (tenant_id, conversation_id, sequence_no);
CREATE INDEX workflow_thread_tenant_conversation_idx
    ON workflow_thread (tenant_id, conversation_id);
CREATE INDEX business_task_tenant_status_created_idx
    ON business_task (tenant_id, status, created_at DESC);
CREATE INDEX business_task_thread_idx
    ON business_task (tenant_id, thread_id, created_at DESC);
CREATE INDEX task_run_thread_created_idx
    ON task_run (tenant_id, thread_id, created_at DESC);
CREATE INDEX task_approval_pending_idx
    ON task_approval (tenant_id, status, expires_at)
    WHERE status = 'pending';
CREATE INDEX idempotency_expiry_idx ON idempotency_record (expires_at);
CREATE INDEX artifact_ref_task_idx ON artifact_ref (tenant_id, task_id, created_at);
CREATE INDEX artifact_ref_expiry_idx ON artifact_ref (expires_at) WHERE expires_at IS NOT NULL;
CREATE INDEX audit_event_tenant_time_idx ON audit_event_index (tenant_id, occurred_at DESC);
CREATE INDEX audit_event_trace_idx ON audit_event_index (tenant_id, trace_id, occurred_at);
CREATE INDEX remote_agent_discovery_idx
    ON remote_agent_registry (tenant_id, agent_id, status, updated_at DESC);

-- Defense in depth: all application connections must set datatalk.tenant_id from verified identity.
-- FORCE prevents the table owner from bypassing these policies; superusers still must not be application roles.
ALTER TABLE conversation ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversation FORCE ROW LEVEL SECURITY;
CREATE POLICY conversation_tenant_policy ON conversation
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE conversation_context ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversation_context FORCE ROW LEVEL SECURITY;
CREATE POLICY conversation_context_tenant_policy ON conversation_context
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE conversation_message ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversation_message FORCE ROW LEVEL SECURITY;
CREATE POLICY conversation_message_tenant_policy ON conversation_message
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE workflow_thread ENABLE ROW LEVEL SECURITY;
ALTER TABLE workflow_thread FORCE ROW LEVEL SECURITY;
CREATE POLICY workflow_thread_tenant_policy ON workflow_thread
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE business_task ENABLE ROW LEVEL SECURITY;
ALTER TABLE business_task FORCE ROW LEVEL SECURITY;
CREATE POLICY business_task_tenant_policy ON business_task
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE task_run ENABLE ROW LEVEL SECURITY;
ALTER TABLE task_run FORCE ROW LEVEL SECURITY;
CREATE POLICY task_run_tenant_policy ON task_run
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE task_approval ENABLE ROW LEVEL SECURITY;
ALTER TABLE task_approval FORCE ROW LEVEL SECURITY;
CREATE POLICY task_approval_tenant_policy ON task_approval
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE idempotency_record ENABLE ROW LEVEL SECURITY;
ALTER TABLE idempotency_record FORCE ROW LEVEL SECURITY;
CREATE POLICY idempotency_record_tenant_policy ON idempotency_record
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE artifact_ref ENABLE ROW LEVEL SECURITY;
ALTER TABLE artifact_ref FORCE ROW LEVEL SECURITY;
CREATE POLICY artifact_ref_tenant_policy ON artifact_ref
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE audit_event_index ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_event_index FORCE ROW LEVEL SECURITY;
CREATE POLICY audit_event_index_tenant_policy ON audit_event_index
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));

ALTER TABLE remote_agent_registry ENABLE ROW LEVEL SECURITY;
ALTER TABLE remote_agent_registry FORCE ROW LEVEL SECURITY;
CREATE POLICY remote_agent_registry_tenant_policy ON remote_agent_registry
    USING (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('datatalk.tenant_id', true), ''));
