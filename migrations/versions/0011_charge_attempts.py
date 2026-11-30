"""Backend hardening: off-session charge attempts, 3D Secure client secrets, invoice retries,
and the SetupIntent of a free-trial checkout.

- charge_attempts: one row per off-session charge we are about to make (a renewal or a usage
  invoice), committed BEFORE the provider is called. Its id is in the idempotency key and in
  the charge's metadata, so a worker that dies between charging and recording replays the very
  same request (same key, same card) instead of making another one on whatever card is current,
  and a webhook for the charge is tied back to the attempt. provider_payment_id is filled in
  when the result is recorded (or a webhook names it). request_key is the customer's
  Idempotency-Key for POST /account/invoices/{id}/pay: one attempt per key. abandoned_at is
  set when we know the attempt never created an intent (the provider has none with its
  charge_attempt_id, or rejected the request outright): it is then neither replayed nor
  flagged, and the next run makes a fresh attempt.
- payments.client_secret: kept for an off-session charge that needs the customer (3D Secure),
  so the account pages can hand it to stripe.confirmCardPayment.
- invoices.retry_count / next_retry_at / first_failed_at: automatic retries of an open usage
  invoice (+1, +3, +5 days after the first failure), then uncollectible.
- orders.setup_intent_id: the SetupIntent of a $0 free-trial checkout, so the job that expires
  abandoned ones can cancel it at the provider too.

Revision ID: 0011
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE charge_attempts (
        id                         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        order_id                   bigint NOT NULL REFERENCES orders,
        attempt                    int NOT NULL CHECK (attempt >= 0),
        provider                   text NOT NULL CHECK (provider IN ('stripe', 'paypal', 'fake')),
        provider_payment_method_id text NOT NULL,
        amount_cents               bigint NOT NULL CHECK (amount_cents > 0),
        currency                   char(3) NOT NULL,
        request_key                text,
        provider_payment_id        text,
        created_at                 timestamptz NOT NULL DEFAULT now(),
        recorded_at                timestamptz,
        abandoned_at               timestamptz,
        UNIQUE (order_id, request_key)
    );
    CREATE INDEX charge_attempts_order_idx ON charge_attempts (order_id, id DESC);
    CREATE INDEX charge_attempts_intent_idx ON charge_attempts (provider, provider_payment_id)
        WHERE provider_payment_id IS NOT NULL;

    ALTER TABLE payments ADD COLUMN client_secret text;

    ALTER TABLE invoices
        ADD COLUMN retry_count     int NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
        ADD COLUMN next_retry_at   timestamptz,
        ADD COLUMN first_failed_at timestamptz;
    CREATE INDEX invoices_retry_idx ON invoices (next_retry_at) WHERE status = 'open';

    ALTER TABLE orders ADD COLUMN setup_intent_id text;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE orders DROP COLUMN setup_intent_id;
    DROP INDEX invoices_retry_idx;
    ALTER TABLE invoices DROP COLUMN first_failed_at, DROP COLUMN next_retry_at, DROP COLUMN retry_count;
    ALTER TABLE payments DROP COLUMN client_secret;
    DROP TABLE charge_attempts;
    """)
