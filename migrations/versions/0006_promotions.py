"""Discounts and single-use redeem codes.

Revision ID: 0006
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE discounts (
        id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        code                citext NOT NULL UNIQUE,
        kind                text NOT NULL CHECK (kind IN ('percent', 'amount')),
        percent_off         int CHECK (percent_off BETWEEN 1 AND 100),
        amount_off_cents    bigint CHECK (amount_off_cents > 0),
        starts_at           timestamptz,
        ends_at             timestamptz,
        max_redemptions     int CHECK (max_redemptions > 0),
        redemption_count    int NOT NULL DEFAULT 0 CHECK (redemption_count >= 0),
        per_customer_limit  int CHECK (per_customer_limit > 0),
        min_subtotal_cents  bigint NOT NULL DEFAULT 0 CHECK (min_subtotal_cents >= 0),
        duration            text NOT NULL DEFAULT 'once' CHECK (duration IN ('once', 'repeating', 'forever')),
        duration_periods    int CHECK (duration_periods > 0),
        active              boolean NOT NULL DEFAULT true,
        created_at          timestamptz NOT NULL DEFAULT now(),
        updated_at          timestamptz NOT NULL DEFAULT now(),
        CHECK ((kind = 'percent') = (percent_off IS NOT NULL)),
        CHECK ((kind = 'amount') = (amount_off_cents IS NOT NULL)),
        CHECK (max_redemptions IS NULL OR redemption_count <= max_redemptions),
        CHECK ((duration = 'repeating') = (duration_periods IS NOT NULL)),
        CHECK (ends_at IS NULL OR starts_at IS NULL OR ends_at > starts_at)
    );

    CREATE TABLE discount_products (
        discount_id bigint NOT NULL REFERENCES discounts ON DELETE CASCADE,
        product_id  bigint NOT NULL REFERENCES products ON DELETE CASCADE,
        PRIMARY KEY (discount_id, product_id)
    );

    CREATE TABLE discount_redemptions (
        id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        discount_id bigint NOT NULL REFERENCES discounts,
        user_id     bigint NOT NULL REFERENCES users,
        order_id    bigint NOT NULL REFERENCES orders,
        created_at  timestamptz NOT NULL DEFAULT now(),
        UNIQUE (discount_id, order_id)
    );
    CREATE INDEX discount_redemptions_user_idx ON discount_redemptions (discount_id, user_id);

    ALTER TABLE orders ADD CONSTRAINT orders_discount_fk FOREIGN KEY (discount_id) REFERENCES discounts;
    ALTER TABLE subscriptions ADD CONSTRAINT subscriptions_discount_fk FOREIGN KEY (discount_id) REFERENCES discounts;

    CREATE TABLE redeem_codes (
        id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        code        text NOT NULL UNIQUE,
        price_id    bigint NOT NULL REFERENCES prices,
        batch       text NOT NULL,
        redeemed_by bigint REFERENCES users,
        redeemed_at timestamptz,
        order_id    bigint UNIQUE REFERENCES orders,
        created_at  timestamptz NOT NULL DEFAULT now(),
        CHECK ((redeemed_by IS NULL) = (redeemed_at IS NULL))
    );
    CREATE INDEX redeem_codes_batch_idx ON redeem_codes (batch);
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE redeem_codes;
    ALTER TABLE subscriptions DROP CONSTRAINT subscriptions_discount_fk;
    ALTER TABLE orders DROP CONSTRAINT orders_discount_fk;
    DROP TABLE discount_redemptions, discount_products, discounts;
    """)
