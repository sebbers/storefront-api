"""Subscriptions and their append-only event history.

Revision ID: 0005
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE subscriptions (
        id                          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        user_id                     bigint NOT NULL REFERENCES users,
        product_id                  bigint NOT NULL REFERENCES products,
        price_id                    bigint NOT NULL REFERENCES prices,
        quantity                    int NOT NULL DEFAULT 1 CHECK (quantity > 0),
        status                      text NOT NULL
                                    CHECK (status IN ('incomplete', 'trialing', 'active', 'past_due', 'canceled')),
        current_period_start        timestamptz NOT NULL,
        current_period_end          timestamptz NOT NULL,
        -- Day of month the billing anchor started on, so Jan 31 -> Feb 28 -> Mar 31 (not Mar 28).
        anchor_day                  int NOT NULL CHECK (anchor_day BETWEEN 1 AND 31),
        cancel_at_period_end        boolean NOT NULL DEFAULT false,
        canceled_at                 timestamptz,
        ended_at                    timestamptz,
        payment_method_id           bigint REFERENCES payment_methods,
        discount_id                 bigint,          -- FK added in 0006
        discount_periods_remaining  int CHECK (discount_periods_remaining >= 0),
        retry_count                 int NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
        next_retry_at               timestamptz,
        created_at                  timestamptz NOT NULL DEFAULT now(),
        updated_at                  timestamptz NOT NULL DEFAULT now(),
        CHECK (current_period_end > current_period_start),
        CHECK ((status = 'canceled') = (ended_at IS NOT NULL))
    );
    -- One live subscription per user per product.
    CREATE UNIQUE INDEX subscriptions_one_live ON subscriptions (user_id, product_id)
        WHERE status IN ('trialing', 'active', 'past_due');
    CREATE INDEX subscriptions_due_idx ON subscriptions (current_period_end)
        WHERE status IN ('trialing', 'active');
    CREATE INDEX subscriptions_retry_idx ON subscriptions (next_retry_at) WHERE status = 'past_due';

    ALTER TABLE orders
        ADD CONSTRAINT orders_subscription_fk FOREIGN KEY (subscription_id) REFERENCES subscriptions;
    CREATE INDEX orders_subscription_idx ON orders (subscription_id) WHERE subscription_id IS NOT NULL;
    -- A renewal charges each billing period at most once.
    ALTER TABLE orders ADD COLUMN period_start timestamptz;
    CREATE UNIQUE INDEX orders_one_renewal_per_period ON orders (subscription_id, period_start)
        WHERE kind = 'renewal';

    CREATE TABLE subscription_events (
        id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        subscription_id bigint NOT NULL REFERENCES subscriptions ON DELETE CASCADE,
        from_status     text,
        to_status       text NOT NULL,
        reason          text NOT NULL,
        order_id        bigint REFERENCES orders,
        created_at      timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX subscription_events_sub_idx ON subscription_events (subscription_id, created_at);
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE subscription_events;
    DROP INDEX orders_one_renewal_per_period;
    ALTER TABLE orders DROP COLUMN period_start;
    DROP INDEX orders_subscription_idx;
    ALTER TABLE orders DROP CONSTRAINT orders_subscription_fk;
    DROP TABLE subscriptions;
    """)
