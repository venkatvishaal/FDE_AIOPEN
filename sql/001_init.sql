-- Initial schema matching docs/API.md section 7.

CREATE TABLE IF NOT EXISTS ndr (
    ndr_id text PRIMARY KEY,
    awb text NOT NULL,
    tenant text NOT NULL,
    brand text NOT NULL,
    reason_code text NOT NULL,
    attempt_no int NOT NULL,
    attempted_at timestamptz NOT NULL,
    payment_mode text NOT NULL,
    cod_amount int NOT NULL,
    city text NOT NULL,
    pincode text NOT NULL,
    preferred_language text NULL,
    item_name text NOT NULL,
    status text NOT NULL,
    raw jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant, awb)
);
CREATE INDEX IF NOT EXISTS idx_ndr_status ON ndr (status);

CREATE TABLE IF NOT EXISTS pii_vault (
    ndr_id text PRIMARY KEY REFERENCES ndr (ndr_id) ON DELETE CASCADE,
    phone text NOT NULL,
    phone_hash text NOT NULL,
    name text NOT NULL,
    line1 text NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pii_vault_phone_hash ON pii_vault (phone_hash);

CREATE TABLE IF NOT EXISTS conversation (
    id uuid PRIMARY KEY,
    ndr_id text NOT NULL UNIQUE REFERENCES ndr (ndr_id) ON DELETE CASCADE,
    token text NOT NULL UNIQUE,
    language text NOT NULL,
    state text NOT NULL,
    reminded_at timestamptz NULL,
    owner text NOT NULL,
    lock_by text NULL,
    lock_until timestamptz NULL,
    address_changes int NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz NULL,
    outcome text NULL
);
CREATE INDEX IF NOT EXISTS idx_conversation_state ON conversation (state);

CREATE TABLE IF NOT EXISTS message (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversation (id) ON DELETE CASCADE,
    direction text NOT NULL,
    author text NOT NULL,
    text text NOT NULL,
    masked_text text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_message_conv_created ON message (conversation_id, created_at);

CREATE TABLE IF NOT EXISTS action_intent (
    intent_id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversation (id) ON DELETE CASCADE,
    ndr_id text NOT NULL REFERENCES ndr (ndr_id) ON DELETE CASCADE,
    awb text NOT NULL,
    action jsonb NOT NULL,
    payload_hash text NOT NULL,
    exp bigint NOT NULL,
    sig text NOT NULL,
    status text NOT NULL,
    attempts int NOT NULL DEFAULT 0,
    last_status int NULL,
    last_error text NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz NULL,
    confirmed_at timestamptz NULL
);
CREATE INDEX IF NOT EXISTS idx_action_intent_status_created ON action_intent (status, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_action_intent_active
    ON action_intent (ndr_id, payload_hash)
    WHERE status IN ('queued', 'sent', 'confirmed');

CREATE TABLE IF NOT EXISTS opt_out (
    phone_hash text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS audit_log (
    seq bigserial PRIMARY KEY,
    ts timestamptz NOT NULL DEFAULT now(),
    actor text NOT NULL,
    event text NOT NULL,
    ref text NOT NULL,
    data_hash text NOT NULL,
    prev_hash text NOT NULL,
    row_hash text NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_cache (
    prompt_hash text NOT NULL,
    model text NOT NULL,
    response jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (prompt_hash, model)
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id bigserial PRIMARY KEY,
    ts timestamptz NOT NULL DEFAULT now(),
    model text NOT NULL,
    in_tokens int NOT NULL,
    out_tokens int NOT NULL,
    cached boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_ts ON llm_usage (ts);

CREATE TABLE IF NOT EXISTS replay_run (
    id uuid PRIMARY KEY,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz NULL,
    chaos boolean NOT NULL DEFAULT false,
    summary jsonb NOT NULL DEFAULT '{}'::jsonb
);
