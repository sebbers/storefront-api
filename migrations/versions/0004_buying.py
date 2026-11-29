"""Carts, orders, payments, refunds, saved payment methods.

Revision ID: 0004
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE carts (
        id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        user_id    bigint REFERENCES users ON DELETE CASCADE,
        token_hash bytea UNIQUE,
        status     text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'converted', 'abandoned')),
        discount_code citext,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        CHECK (user_id IS NOT NULL OR token_hash IS NOT NULL)
    );
    -- One open cart per user.
    CREATE UNIQUE INDEX carts_one_open_per_user ON carts (user_id) WHERE status = 'open' AND user_id IS NOT NULL;

    CREATE TABLE cart_items (
        id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        cart_id    bigint NOT NULL REFERENCES carts ON DELETE CASCADE,
        price_id   bigint NOT NULL REFERENCES prices,
        quantity   int NOT NULL CHECK (quantity > 0 AND quantity <= 100),
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (cart_id, price_id)
    );

    CREATE SEQUENCE order_number_seq START 10001;

    CREATE TABLE orders (
        id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        number          text NOT NULL UNIQUE DEFAULT ('SF-' || nextval('order_number_seq')),
        user_id         bigint NOT NULL REFERENCES users,
        kind            text NOT NULL CHECK (kind IN ('checkout', 'renewal', 'redemption', 'invoice')),
        status          text NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'paid', 'failed', 'canceled', 'partially_refunded', 'refunded')),
        currency        char(3) NOT NULL DEFAULT 'USD',
        subtotal_cents  bigint NOT NULL CHECK (subtotal_cents >= 0),
        discount_cents  bigint NOT NULL DEFAULT 0 CHECK (discount_cents >= 0),
        tax_cents       bigint NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
        total_cents     bigint NOT NULL CHECK (total_cents >= 0),
        discount_id     bigint,             -- FK added in 0006
        subscription_id bigint,             -- FK added in 0005
        billing_address jsonb,
        tax_detail      jsonb,
        cart_id         bigint REFERENCES carts,
        paid_at         timestamptz,
        created_at      timestamptz NOT NULL DEFAULT now(),
        updated_at      timestamptz NOT NULL DEFAULT now(),
        CHECK (total_cents = subtotal_cents - discount_cents + tax_cents),
        CHECK ((status IN ('paid', 'partially_refunded', 'refunded')) = (paid_at IS NOT NULL))
    );
    CREATE INDEX orders_user_idx ON orders (user_id, created_at DESC);
    CREATE INDEX orders_created_idx ON orders (created_at DESC, id DESC);
    CREATE INDEX orders_status_idx ON orders (status, created_at DESC);
    CREATE INDEX orders_number_trgm_idx ON orders USING gin (number gin_trgm_ops);
    -- A cart converts into at most one order.
    CREATE UNIQUE INDEX orders_one_per_cart ON orders (cart_id) WHERE cart_id IS NOT NULL;

    CREATE TABLE order_items (
        id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        order_id          bigint NOT NULL REFERENCES orders ON DELETE CASCADE,
        product_id        bigint NOT NULL REFERENCES products,
        price_id          bigint REFERENCES prices,
        -- Snapshots: renaming a product or changing a price never rewrites history (C9).
        product_name      text NOT NULL,
        price_kind        text NOT NULL CHECK (price_kind IN ('one_time', 'recurring', 'usage')),
        unit_amount_cents bigint NOT NULL CHECK (unit_amount_cents >= 0),
        quantity          int NOT NULL CHECK (quantity > 0),
        discount_cents    bigint NOT NULL DEFAULT 0 CHECK (discount_cents >= 0),
        tax_cents         bigint NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
        tax_rate_bps      int,
        tax_jurisdiction  text,
        line_total_cents  bigint NOT NULL CHECK (line_total_cents >= 0),
        created_at        timestamptz NOT NULL DEFAULT now(),
        CHECK (line_total_cents = unit_amount_cents * quantity - discount_cents + tax_cents)
    );
    CREATE INDEX order_items_order_idx ON order_items (order_id);
    CREATE INDEX order_items_product_idx ON order_items (product_id);

    ALTER TABLE license_keys
        ADD CONSTRAINT license_keys_order_item_fk FOREIGN KEY (order_item_id) REFERENCES order_items;

    CREATE TABLE payments (
        id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        order_id            bigint NOT NULL REFERENCES orders,
        provider            text NOT NULL CHECK (provider IN ('stripe', 'paypal', 'fake')),
        provider_payment_id text NOT NULL,
        amount_cents        bigint NOT NULL CHECK (amount_cents > 0),
        currency            char(3) NOT NULL DEFAULT 'USD',
        status              text NOT NULL
                            CHECK (status IN ('requires_action', 'processing', 'succeeded', 'failed', 'canceled')),
        failure_code        text,
        failure_message     text,
        created_at          timestamptz NOT NULL DEFAULT now(),
        updated_at          timestamptz NOT NULL DEFAULT now(),
        UNIQUE (provider, provider_payment_id)
    );
    CREATE INDEX payments_order_idx ON payments (order_id);

    CREATE TABLE refunds (
        id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        payment_id         bigint NOT NULL REFERENCES payments,
        amount_cents       bigint NOT NULL CHECK (amount_cents > 0),
        reason             text NOT NULL DEFAULT '',
        status             text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'succeeded', 'failed')),
        provider_refund_id text UNIQUE,
        failure_message    text,
        created_by         bigint REFERENCES users,
        created_at         timestamptz NOT NULL DEFAULT now(),
        updated_at         timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX refunds_payment_idx ON refunds (payment_id);

    CREATE TABLE payment_methods (
        id                         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        user_id                    bigint NOT NULL REFERENCES users ON DELETE CASCADE,
        provider                   text NOT NULL CHECK (provider IN ('stripe', 'paypal', 'fake')),
        provider_payment_method_id text NOT NULL UNIQUE,
        brand                      text NOT NULL DEFAULT '',
        last4                      char(4),
        exp_month                  int CHECK (exp_month BETWEEN 1 AND 12),
        exp_year                   int,
        is_default                 boolean NOT NULL DEFAULT false,
        detached_at                timestamptz,
        created_at                 timestamptz NOT NULL DEFAULT now()
    );
    CREATE UNIQUE INDEX payment_methods_one_default ON payment_methods (user_id)
        WHERE is_default AND detached_at IS NULL;

    -- Customer search for admin (email and name).
    CREATE INDEX users_email_trgm_idx ON users USING gin ((email::text) gin_trgm_ops);
    CREATE INDEX users_name_trgm_idx ON users USING gin (name gin_trgm_ops);
    """)


def downgrade() -> None:
    op.execute("""
    DROP INDEX users_name_trgm_idx, users_email_trgm_idx;
    DROP TABLE payment_methods, refunds, payments;
    ALTER TABLE license_keys DROP CONSTRAINT license_keys_order_item_fk;
    DROP TABLE order_items, orders;
    DROP SEQUENCE order_number_seq;
    DROP TABLE cart_items, carts;
    """)
