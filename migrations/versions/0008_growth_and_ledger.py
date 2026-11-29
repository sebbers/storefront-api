"""Usage metering and invoices, experiments and analytics events, the double-entry ledger,
and OAuth identities.

Revision ID: 0008
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    -- ---------- Usage-based billing ----------
    CREATE TABLE meters (
        id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        product_id        bigint NOT NULL REFERENCES products,
        key               text NOT NULL UNIQUE CHECK (key ~ '^[a-z0-9_.]+$'),  -- e.g. api.calls
        name              text NOT NULL,
        unit              text NOT NULL,      -- e.g. "call", "GB"
        aggregation       text NOT NULL DEFAULT 'sum' CHECK (aggregation IN ('sum', 'max', 'count')),
        -- Graduated tiers: [{"up_to": 1000, "unit_cents": 0}, {"up_to": null, "unit_cents": 2}]
        tiers             jsonb NOT NULL,
        active            boolean NOT NULL DEFAULT true,
        created_at        timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE usage_events (
        id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        meter_id        bigint NOT NULL REFERENCES meters,
        user_id         bigint NOT NULL REFERENCES users,
        quantity        bigint NOT NULL CHECK (quantity >= 0),
        occurred_at     timestamptz NOT NULL,
        idempotency_key text NOT NULL,
        invoice_id      bigint,                -- set when billed; FK below
        created_at      timestamptz NOT NULL DEFAULT now(),
        -- Ingestion is idempotent: the same event sent twice is stored once.
        UNIQUE (user_id, idempotency_key)
    );
    CREATE INDEX usage_events_unbilled_idx ON usage_events (user_id, meter_id, occurred_at)
        WHERE invoice_id IS NULL;

    CREATE TABLE invoices (
        id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        user_id        bigint NOT NULL REFERENCES users,
        period_start   timestamptz NOT NULL,
        period_end     timestamptz NOT NULL,
        status         text NOT NULL DEFAULT 'draft'
                       CHECK (status IN ('draft', 'open', 'paid', 'void', 'uncollectible')),
        subtotal_cents bigint NOT NULL DEFAULT 0 CHECK (subtotal_cents >= 0),
        order_id       bigint UNIQUE REFERENCES orders,
        finalized_at   timestamptz,
        created_at     timestamptz NOT NULL DEFAULT now(),
        CHECK (period_end > period_start),
        -- An invoice run for a period is idempotent: one invoice per customer per period.
        UNIQUE (user_id, period_start, period_end)
    );
    ALTER TABLE usage_events ADD CONSTRAINT usage_events_invoice_fk FOREIGN KEY (invoice_id) REFERENCES invoices;

    CREATE TABLE invoice_lines (
        id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        invoice_id   bigint NOT NULL REFERENCES invoices ON DELETE CASCADE,
        meter_id     bigint NOT NULL REFERENCES meters,
        quantity     bigint NOT NULL CHECK (quantity >= 0),
        amount_cents bigint NOT NULL CHECK (amount_cents >= 0),
        tier_detail  jsonb NOT NULL,
        UNIQUE (invoice_id, meter_id)
    );

    -- ---------- Experiments and analytics ----------
    CREATE TABLE experiments (
        id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        key         text NOT NULL UNIQUE CHECK (key ~ '^[a-z0-9_-]+$'),
        description text NOT NULL DEFAULT '',
        -- [{"key": "control", "weight": 50}, {"key": "annual_first", "weight": 50}]
        variants    jsonb NOT NULL,
        status      text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'running', 'stopped')),
        started_at  timestamptz,
        stopped_at  timestamptz,
        created_at  timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE experiment_assignments (
        experiment_id bigint NOT NULL REFERENCES experiments ON DELETE CASCADE,
        visitor_id    text NOT NULL,          -- anonymous cookie id; linked to a user on login
        user_id       bigint REFERENCES users,
        variant       text NOT NULL,
        assigned_at   timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (experiment_id, visitor_id)
    );

    CREATE TABLE events (
        id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        visitor_id  text NOT NULL,
        user_id     bigint REFERENCES users,
        name        text NOT NULL,            -- page_view, add_to_cart, checkout_started, order_paid
        properties  jsonb NOT NULL DEFAULT '{}',
        occurred_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX events_name_time_idx ON events (name, occurred_at);
    CREATE INDEX events_visitor_idx ON events (visitor_id, occurred_at);

    -- ---------- Double-entry ledger ----------
    CREATE TABLE ledger_accounts (
        id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        code       text NOT NULL UNIQUE,     -- e.g. cash:stripe, revenue:sales, liability:tax_payable
        name       text NOT NULL,
        type       text NOT NULL CHECK (type IN ('asset', 'liability', 'revenue', 'expense', 'equity')),
        created_at timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE ledger_transactions (
        id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        description    text NOT NULL,
        source_type    text NOT NULL,         -- payment, refund, invoice
        source_id      bigint NOT NULL,
        occurred_at    timestamptz NOT NULL DEFAULT now(),
        created_at     timestamptz NOT NULL DEFAULT now(),
        -- Posting is idempotent: one transaction per source event.
        UNIQUE (source_type, source_id)
    );

    CREATE TABLE ledger_entries (
        id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        transaction_id bigint NOT NULL REFERENCES ledger_transactions ON DELETE RESTRICT,
        account_id     bigint NOT NULL REFERENCES ledger_accounts,
        -- Positive = debit, negative = credit. Every transaction sums to zero.
        amount_cents   bigint NOT NULL CHECK (amount_cents <> 0),
        currency       char(3) NOT NULL DEFAULT 'USD'
    );
    CREATE INDEX ledger_entries_tx_idx ON ledger_entries (transaction_id);
    CREATE INDEX ledger_entries_account_idx ON ledger_entries (account_id);

    -- Enforced at commit: each ledger transaction balances to zero.
    CREATE FUNCTION ledger_transaction_balances() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE total bigint;
    BEGIN
        SELECT coalesce(sum(amount_cents), 0) INTO total
          FROM ledger_entries WHERE transaction_id = NEW.transaction_id;
        IF total <> 0 THEN
            RAISE EXCEPTION 'ledger transaction % does not balance (off by % cents)',
                NEW.transaction_id, total USING ERRCODE = 'check_violation';
        END IF;
        RETURN NULL;
    END $$;
    CREATE CONSTRAINT TRIGGER ledger_entries_balance
        AFTER INSERT OR UPDATE ON ledger_entries
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION ledger_transaction_balances();

    CREATE FUNCTION ledger_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'the ledger is append-only: post a reversing transaction'
            USING ERRCODE = 'insufficient_privilege';
    END $$;
    CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE OR DELETE ON ledger_entries
        FOR EACH ROW EXECUTE FUNCTION ledger_append_only();

    CREATE TABLE reconciliation_runs (
        id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        run_date      date NOT NULL UNIQUE,
        status        text NOT NULL CHECK (status IN ('balanced', 'mismatched')),
        summary       jsonb NOT NULL,
        created_at    timestamptz NOT NULL DEFAULT now()
    );

    -- ---------- OAuth ----------
    CREATE TABLE oauth_identities (
        id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        user_id          bigint NOT NULL REFERENCES users ON DELETE CASCADE,
        provider         text NOT NULL CHECK (provider IN ('github', 'google')),
        provider_user_id text NOT NULL,
        email            citext,
        created_at       timestamptz NOT NULL DEFAULT now(),
        UNIQUE (provider, provider_user_id),
        UNIQUE (user_id, provider)
    );
    CREATE TABLE oauth_states (
        state_hash    bytea PRIMARY KEY,
        provider      text NOT NULL,
        code_verifier text NOT NULL,
        redirect_to   text NOT NULL DEFAULT '/',
        expires_at    timestamptz NOT NULL,
        created_at    timestamptz NOT NULL DEFAULT now()
    );
    ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL;  -- OAuth-only accounts
    """)


def downgrade() -> None:
    op.execute("""
    DELETE FROM users WHERE password_hash IS NULL;
    ALTER TABLE users ALTER COLUMN password_hash SET NOT NULL;
    DROP TABLE oauth_states, oauth_identities, reconciliation_runs;
    DROP TRIGGER ledger_entries_append_only ON ledger_entries;
    DROP FUNCTION ledger_append_only();
    DROP TRIGGER ledger_entries_balance ON ledger_entries;
    DROP FUNCTION ledger_transaction_balances();
    DROP TABLE ledger_entries, ledger_transactions, ledger_accounts;
    DROP TABLE events, experiment_assignments, experiments;
    ALTER TABLE usage_events DROP CONSTRAINT usage_events_invoice_fk;
    DROP TABLE invoice_lines, invoices, usage_events, meters;
    """)
