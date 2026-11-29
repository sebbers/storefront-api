"""Follow-ups from the stage 1 reviews.

- order_items snapshot whether the product delivers a license key and its download URL, so
  editing a product never changes what an old order delivers (C9).
- One order item with quantity N gets N license keys: license_keys.order_item_id is no longer
  UNIQUE. A key still belongs to at most one item (it's a single column on the key's row), so
  "no key assigned twice" (C3) still holds.
- Indexes the reviews asked for: webhook lookups by the payment intent id, events by user,
  and a backstop so order_paid is recorded once per order.

Revision ID: 0009
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE order_items
        ADD COLUMN delivers_license_key boolean NOT NULL DEFAULT false,
        ADD COLUMN download_url text;
    UPDATE order_items oi
       SET delivers_license_key = p.delivers_license_key, download_url = p.download_url
      FROM products p WHERE p.id = oi.product_id;

    ALTER TABLE license_keys DROP CONSTRAINT license_keys_order_item_id_key;
    CREATE INDEX license_keys_order_item_idx ON license_keys (order_item_id) WHERE order_item_id IS NOT NULL;

    CREATE INDEX webhook_events_object_id_idx ON webhook_events ((payload->'data'->'object'->>'id'));
    CREATE INDEX events_user_idx ON events (user_id, occurred_at) WHERE user_id IS NOT NULL;
    CREATE UNIQUE INDEX events_order_paid_once ON events ((properties->>'order_id')) WHERE name = 'order_paid';
    """)


def downgrade() -> None:
    op.execute("""
    DROP INDEX events_order_paid_once, events_user_idx, webhook_events_object_id_idx;
    DROP INDEX license_keys_order_item_idx;
    ALTER TABLE license_keys ADD CONSTRAINT license_keys_order_item_id_key UNIQUE (order_item_id);
    ALTER TABLE order_items DROP COLUMN download_url, DROP COLUMN delivers_license_key;
    """)
