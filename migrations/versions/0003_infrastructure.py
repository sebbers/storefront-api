"""Infrastructure: job queue, audit log, webhook inbox, idempotency keys.

Revision ID: 0003
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE jobs (
        id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        kind         text NOT NULL,
        payload      jsonb NOT NULL DEFAULT '{}',
        dedupe_key   text,
        status       text NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'dead')),
        run_at       timestamptz NOT NULL DEFAULT now(),
        attempts     int NOT NULL DEFAULT 0,
        max_attempts int NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
        locked_by    text,
        locked_until timestamptz,
        last_error   text,
        request_id   text,
        finished_at  timestamptz,
        created_at   timestamptz NOT NULL DEFAULT now(),
        updated_at   timestamptz NOT NULL DEFAULT now(),
        CHECK ((status = 'running') = (locked_until IS NOT NULL))
    );
    CREATE UNIQUE INDEX jobs_dedupe_key_idx ON jobs (dedupe_key) WHERE dedupe_key IS NOT NULL;
    CREATE INDEX jobs_ready_idx ON jobs (run_at) WHERE status = 'queued';
    CREATE INDEX jobs_lease_idx ON jobs (locked_until) WHERE status = 'running';

    CREATE TABLE audit_log (
        id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        actor_id    bigint REFERENCES users ON DELETE SET NULL,
        action      text NOT NULL,
        entity_type text NOT NULL,
        entity_id   bigint,
        before      jsonb,
        after       jsonb,
        request_id  text,
        created_at  timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX audit_log_entity_idx ON audit_log (entity_type, entity_id, created_at);
    CREATE INDEX audit_log_actor_idx ON audit_log (actor_id, created_at);

    CREATE FUNCTION audit_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'audit_log is append-only' USING ERRCODE = 'insufficient_privilege';
    END $$;
    CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
        FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();

    CREATE TABLE webhook_events (
        id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        provider     text NOT NULL CHECK (provider IN ('stripe', 'paypal')),
        event_id     text NOT NULL,
        type         text NOT NULL,
        payload      jsonb NOT NULL,
        received_at  timestamptz NOT NULL DEFAULT now(),
        processed_at timestamptz,
        attempts     int NOT NULL DEFAULT 0,
        last_error   text,
        UNIQUE (provider, event_id)
    );
    CREATE INDEX webhook_events_received_idx ON webhook_events (received_at DESC);

    CREATE TABLE idempotency_keys (
        id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        key           text NOT NULL CHECK (length(key) BETWEEN 8 AND 255),
        user_id       bigint REFERENCES users ON DELETE CASCADE,
        scope         text NOT NULL,  -- user id or guest cart token hash, so keys never collide
        endpoint      text NOT NULL,
        request_hash  bytea NOT NULL,
        status        text NOT NULL DEFAULT 'in_progress' CHECK (status IN ('in_progress', 'completed')),
        response_code int,
        response_body jsonb,
        expires_at    timestamptz NOT NULL,
        created_at    timestamptz NOT NULL DEFAULT now(),
        UNIQUE (scope, endpoint, key)
    );
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE idempotency_keys, webhook_events;
    DROP TRIGGER audit_log_append_only ON audit_log;
    DROP FUNCTION audit_log_append_only();
    DROP TABLE audit_log, jobs;
    """)
