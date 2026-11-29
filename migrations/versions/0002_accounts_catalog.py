"""Accounts, auth and catalog.

Revision ID: 0002
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE users (
        id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        email              citext NOT NULL UNIQUE,
        password_hash      text NOT NULL,
        name               text NOT NULL DEFAULT '',
        role               text NOT NULL DEFAULT 'customer' CHECK (role IN ('customer', 'admin')),
        email_verified_at  timestamptz,
        stripe_customer_id text UNIQUE,
        created_at         timestamptz NOT NULL DEFAULT now(),
        updated_at         timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE sessions (
        id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        token_hash   bytea NOT NULL UNIQUE,
        user_id      bigint NOT NULL REFERENCES users ON DELETE CASCADE,
        expires_at   timestamptz NOT NULL,
        last_seen_at timestamptz NOT NULL DEFAULT now(),
        revoked_at   timestamptz,
        ip           inet,
        user_agent   text,
        created_at   timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX sessions_user_idx ON sessions (user_id);

    CREATE TABLE auth_tokens (
        id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        purpose    text NOT NULL CHECK (purpose IN ('verify_email', 'reset_password', 'change_email')),
        token_hash bytea NOT NULL UNIQUE,
        user_id    bigint NOT NULL REFERENCES users ON DELETE CASCADE,
        new_email  citext,
        expires_at timestamptz NOT NULL,
        used_at    timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((purpose = 'change_email') = (new_email IS NOT NULL))
    );

    CREATE TABLE login_attempts (
        id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        email      citext NOT NULL,
        ip         inet,
        succeeded  boolean NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX login_attempts_email_idx ON login_attempts (email, created_at);
    CREATE INDEX login_attempts_ip_idx ON login_attempts (ip, created_at);

    CREATE TABLE categories (
        id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        slug       text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),
        name       text NOT NULL,
        position   int NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE products (
        id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        slug                  text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),
        name                  text NOT NULL,
        description           text NOT NULL DEFAULT '',
        status                text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'active', 'archived')),
        category_id           bigint REFERENCES categories ON DELETE SET NULL,
        delivers_license_key  boolean NOT NULL DEFAULT false,
        download_url          text,
        created_at            timestamptz NOT NULL DEFAULT now(),
        updated_at            timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX products_category_idx ON products (category_id) WHERE status = 'active';
    CREATE INDEX products_name_trgm_idx ON products USING gin (name gin_trgm_ops);

    CREATE TABLE product_images (
        id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        product_id bigint NOT NULL REFERENCES products ON DELETE CASCADE,
        url        text NOT NULL,
        alt        text NOT NULL DEFAULT '',
        position   int NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (product_id, position)
    );

    -- Prices are immutable: changing a price means a new row and deactivating the old one,
    -- so orders and subscriptions keep pointing at what was actually charged.
    CREATE TABLE prices (
        id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        product_id     bigint NOT NULL REFERENCES products ON DELETE RESTRICT,
        amount_cents   bigint NOT NULL CHECK (amount_cents >= 0),
        currency       char(3) NOT NULL DEFAULT 'USD' CHECK (currency = 'USD'),
        kind           text NOT NULL CHECK (kind IN ('one_time', 'recurring')),
        interval       text CHECK (interval IN ('month', 'year')),
        interval_count int NOT NULL DEFAULT 1 CHECK (interval_count > 0),
        trial_days     int NOT NULL DEFAULT 0 CHECK (trial_days >= 0),
        active         boolean NOT NULL DEFAULT true,
        created_at     timestamptz NOT NULL DEFAULT now(),
        CHECK ((kind = 'recurring') = (interval IS NOT NULL)),
        CHECK (kind = 'recurring' OR trial_days = 0)
    );
    CREATE INDEX prices_product_active_idx ON prices (product_id) WHERE active;

    -- Columns that may never change once a price exists.
    CREATE FUNCTION prices_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF (NEW.product_id, NEW.amount_cents, NEW.currency, NEW.kind, NEW.interval,
            NEW.interval_count, NEW.trial_days)
           IS DISTINCT FROM
           (OLD.product_id, OLD.amount_cents, OLD.currency, OLD.kind, OLD.interval,
            OLD.interval_count, OLD.trial_days) THEN
            RAISE EXCEPTION 'prices are immutable: create a new price instead'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END $$;
    CREATE TRIGGER prices_immutable BEFORE UPDATE ON prices
        FOR EACH ROW EXECUTE FUNCTION prices_immutable();

    CREATE TABLE license_keys (
        id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        product_id    bigint NOT NULL REFERENCES products ON DELETE CASCADE,
        key           text NOT NULL UNIQUE,
        order_item_id bigint UNIQUE,  -- FK added with order_items in 0003
        assigned_at   timestamptz,
        revoked_at    timestamptz,
        created_at    timestamptz NOT NULL DEFAULT now(),
        CHECK ((order_item_id IS NULL) = (assigned_at IS NULL))
    );
    CREATE INDEX license_keys_free_idx ON license_keys (product_id, id) WHERE order_item_id IS NULL;
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE license_keys;
    DROP TRIGGER prices_immutable ON prices;
    DROP FUNCTION prices_immutable();
    DROP TABLE prices, product_images, products, categories;
    DROP TABLE login_attempts, auth_tokens, sessions, users;
    """)
