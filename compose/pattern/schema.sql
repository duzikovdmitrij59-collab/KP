CREATE TABLE IF NOT EXISTS budgets (
    scope text PRIMARY KEY,
    limits jsonb NOT NULL,
    allocated jsonb NOT NULL,
    reserved jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS lab_config (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    mode text NOT NULL DEFAULT 'protected',
    paused boolean NOT NULL DEFAULT false,
    rate_limit integer NOT NULL DEFAULT 1000 CHECK(rate_limit > 0),
    blocked boolean NOT NULL DEFAULT false
);
ALTER TABLE lab_config ADD COLUMN IF NOT EXISTS blocked boolean NOT NULL DEFAULT false;
INSERT INTO lab_config(id) VALUES(true) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS requests (
    id uuid PRIMARY KEY,
    actor text NOT NULL,
    project text NOT NULL,
    client_key uuid NOT NULL,
    fingerprint text NOT NULL,
    params jsonb NOT NULL,
    resource jsonb NOT NULL,
    state text NOT NULL CHECK(state IN ('admitted','executing','unknown','completed','rejected','failed')),
    held text NOT NULL CHECK(held IN ('none','reserved','allocated')),
    reason text,
    attempt_id uuid,
    lease_until timestamptz,
    object_id text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(actor, project, client_key)
);
CREATE INDEX IF NOT EXISTS requests_queue ON requests(state, lease_until);
CREATE TABLE IF NOT EXISTS events (
    seq bigserial PRIMARY KEY,
    operation_id uuid NOT NULL REFERENCES requests(id),
    state text NOT NULL,
    details text NOT NULL,
    at timestamptz NOT NULL DEFAULT clock_timestamp()
);
