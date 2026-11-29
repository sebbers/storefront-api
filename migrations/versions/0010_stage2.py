"""Stage 2 schema follow-ups proposed by the tracks (performance docs and open questions).

Indexes are plain CREATE INDEX inside the migration's transaction, which blocks writes to
each table while it builds. On a large production table, build them beforehand with
CREATE INDEX CONCURRENTLY under the same names and stamp past this revision, or schedule the
migration in a quiet window.

Deliberately NOT included (they need code or product decisions; see the stage 2 report):
tax_rates exclusion by postal_code, finer-than-bps tax rates, orders.payment_method_id,
payments/refunds succeeded_at columns, ledger balance snapshots, daily_product_sales rollup,
experiment_exclusions, and the webhook_events payment_intent expression index (no query uses
it yet).

Revision ID: 0010
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    -- platform (docs/decisions/0007-performance.md): revenue-by-day and other paid-order
    -- reports range-scan paid_at and read only id/total_cents (index-only scan). Partial:
    -- unpaid orders never appear in those reports.
    CREATE INDEX orders_paid_at_idx ON orders (paid_at) INCLUDE (id, total_cents) WHERE paid_at IS NOT NULL;

    -- platform: the reports group by the UTC day of paid_at / created_at. Expression statistics
    -- give the planner real row estimates for those groups (it otherwise guesses 200 rows/day).
    CREATE STATISTICS orders_paid_day_stats ON ((paid_at AT TIME ZONE 'UTC')::date) FROM orders;
    CREATE STATISTICS refunds_created_day_stats ON ((created_at AT TIME ZONE 'UTC')::date) FROM refunds;

    -- platform: top-products and per-order item reads become index-only. Leads with order_id,
    -- so it also serves everything order_items_order_idx did (dropped below; verified on PG 17).
    CREATE INDEX order_items_order_product_idx ON order_items (order_id)
        INCLUDE (product_id, quantity, line_total_cents);
    DROP INDEX order_items_order_idx;

    -- platform: account order history and ops' customer arm page by (user_id, created_at, id);
    -- the id tie-break lets keyset pagination use the index as an index condition. Supersedes
    -- orders_user_idx (user_id, created_at DESC), dropped below (verified on PG 17).
    CREATE INDEX orders_user_created_id_idx ON orders (user_id, created_at DESC, id DESC);
    DROP INDEX orders_user_idx;

    -- platform: the Prometheus job-queue collector and ops' job stats count dead jobs by kind
    -- on every scrape; dead jobs are few, the jobs table is large.
    CREATE INDEX jobs_dead_idx ON jobs (kind) WHERE status = 'dead';

    -- ops (docs/decisions/0003-admin-order-search.md): GET /admin/orders?sort=total is a seq
    -- scan + top-N without it (48 ms -> 0.8 ms at 100k orders).
    CREATE INDEX orders_total_idx ON orders (total_cents DESC, id DESC);

    -- ops: the unsearched GET /admin/customers list pages users newest first (8.6 ms -> 0.6 ms
    -- at 50k users).
    CREATE INDEX users_created_idx ON users (created_at DESC, id DESC);

    -- ops: status-filtered admin order lists sort by (created_at, id); adding id removes the
    -- incremental sort for the keyset tie-break. Replaces orders_status_idx (same prefix).
    CREATE INDEX orders_status_created_idx ON orders (status, created_at DESC, id DESC);
    DROP INDEX orders_status_idx;

    -- ledger (open question): trial balance as_of and reconciliation's date-range branch filter
    -- ledger_transactions by occurred_at.
    CREATE INDEX ledger_transactions_occurred_at_idx ON ledger_transactions (occurred_at);

    -- ledger: daily reconciliation buckets succeeded payments and refunds by updated_at.
    CREATE INDEX payments_succeeded_updated_at_idx ON payments (updated_at) WHERE status = 'succeeded';
    CREATE INDEX refunds_succeeded_updated_at_idx ON refunds (updated_at) WHERE status = 'succeeded';

    -- usage (open question): usage_events has no index on invoice_id; any lookup of an
    -- invoice's events (admin views, support queries) would scan the whole, ever-growing table.
    CREATE INDEX usage_events_invoice_idx ON usage_events (invoice_id) WHERE invoice_id IS NOT NULL;

    -- ledger (open question / review spec gap): ledger_entries is append-only but transaction
    -- headers could still be UPDATEd (occurred_at, source_id) or an empty header DELETEd. Reuse
    -- 0008's ledger_append_only() so headers are append-only too. TRUNCATE is unaffected.
    CREATE TRIGGER ledger_transactions_append_only BEFORE UPDATE OR DELETE ON ledger_transactions
        FOR EACH ROW EXECUTE FUNCTION ledger_append_only();
    """)


def downgrade() -> None:
    op.execute("""
    DROP TRIGGER ledger_transactions_append_only ON ledger_transactions;
    DROP INDEX usage_events_invoice_idx;
    DROP INDEX refunds_succeeded_updated_at_idx, payments_succeeded_updated_at_idx;
    DROP INDEX ledger_transactions_occurred_at_idx;
    CREATE INDEX orders_status_idx ON orders (status, created_at DESC);
    DROP INDEX orders_status_created_idx;
    DROP INDEX users_created_idx;
    DROP INDEX orders_total_idx;
    DROP INDEX jobs_dead_idx;
    CREATE INDEX orders_user_idx ON orders (user_id, created_at DESC);
    DROP INDEX orders_user_created_id_idx;
    CREATE INDEX order_items_order_idx ON order_items (order_id);
    DROP INDEX order_items_order_product_idx;
    DROP STATISTICS refunds_created_day_stats, orders_paid_day_stats;
    DROP INDEX orders_paid_at_idx;
    """)
