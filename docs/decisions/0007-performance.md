# 0007: Performance at volume: query plans, proposed indexes and rewrites

Status: proposed (stage 2, platform track). The indexes below need a migration, which this
track can't add: the DDL is collected at the end for the integrator.

## Setup

- **Data:** `scripts/load_test_data.py --scale 2`: 200,000 customers, 2,000,000 orders over two
  years (2.8M items, 2M payments, 60k refunds), 40,000 subscriptions, 4,000,000 events, 950k
  jobs, 1.96M ledger transactions / 4.87M entries. 18.9M rows, 4.2 GB, generated in 325 s
  (scale 1 takes 155 s). Scale 2 is the largest I ran: it keeps a full regenerate under six
  minutes, and every query below already shows its asymptotic behaviour at this size.
- **Machine:** Apple M2 Pro (12 cores), 16 GB, PostgreSQL 19.0 (Homebrew) with stock settings
  (`shared_buffers` 128MB, `work_mem` 4MB). `VACUUM (ANALYZE)` after loading.
- **Method:** a harness runs the app's own functions (`catalog_service.list_public_products`,
  `orders_repo.list_for_user`, `metrics_service.dashboard`, the `/metrics` job collector),
  captures every statement *with its bound parameters* at the DBAPI layer, and runs
  `EXPLAIN (ANALYZE, BUFFERS)` on exactly that. Times are the best of three warm runs.
  The admin order search (ops track, not on main yet) and the ledger trial balance (ledger
  track) use the representative SQL shown in their sections.
- **After** = the indexes and statistics in "Proposed DDL", created in that database only,
  plus query rewrites measured on the same data and checked to return identical results.

## Summary

| Query | Before | After | What changed |
|---|---:|---:|---|
| Catalog: category page (24 products + prices + first images) | 0.15 ms | 0.15 ms | nothing needed (4 queries, all index scans) |
| Catalog: search "pixel studio" | 0.36 ms | 0.35 ms | nothing needed (trigram GIN) |
| Account orders, typical customer (8 orders) | 0.02 ms | 0.02 ms | nothing needed |
| Account orders, heaviest customer (4,389 orders), page 1 / page 100 | 0.04 ms | 0.04 ms | fine with custom plans |
| Account orders, heaviest customer, page 200 under a generic plan | 5.6 ms | **0.05 ms** | next-page statement without the `IS NULL OR` + `(user_id, created_at DESC, id DESC)` |
| Admin metrics: revenue by day, 30 days | 73 ms | **15 ms** | partial covering index on `paid_at` |
| Admin metrics: revenue by day, 365 days | 522 ms | **94 ms** | expression statistics (no more spilling sort) + index |
| Admin metrics: active subscriptions by day, 30 / 365 days | 304 / 3,280 ms | **41 / 43 ms** | rewrite: running sum of deltas instead of days x intervals |
| Admin metrics: top products, 30 days | 220 ms | **93 ms** | covering index on `order_items (order_id)` |
| Admin metrics: top products, 365 days | 882 ms | 760 ms | needs a rollup (below) |
| Admin metrics: funnel, 30 / 365 days | 234 / 7,260 ms | 210 / **2,266 ms** | `COLLATE "C"` on visitor_id (1,940 ms with work_mem 64MB too) |
| Admin metrics: MRR, churn, refunds | 10 / 35 / 4 ms | same | nothing needed |
| Admin order search, rare email / rare order number / no match | 645 / 635 / 561 ms | **6 / 0.04 / 0.03 ms** | rewrite: exact-number lookup, index-driven branches instead of OR across a join |
| Admin order search, common name ("hopper", 10% of customers) | 0.7 ms | 0.7 ms | keep the recency walk for dense matches (adaptive) |
| `/metrics` scrape: job counts by kind and status | 19 ms | **0.07 ms** | partial index for dead jobs |
| Ledger trial balance (4.87M entries) | 292 ms | 284 ms | needs stored balances (below) |

The whole 365-day dashboard (seven queries) goes from 12.0 s to 3.2 s with the DDL and the
two analytics rewrites, and the 30-day view (the default) from 0.89 s to 0.41 s.

## Catalog listing and search

The catalog doesn't grow with orders (200 products here), so it stays tiny:
`search_products` is an index/seq scan over 200 rows and `prices_for` / `first_images` are
`= ANY(:ids)` index scans. Search uses `products_name_trgm_idx`:

```
Bitmap Heap Scan on products p ... (actual time=0.2..0.3 rows=24)
  Recheck Cond: ((name ~~* '%pixel studio%') OR (name % 'pixel studio'))
  ->  BitmapOr -> Bitmap Index Scan on products_name_trgm_idx (x2)
Execution Time: 0.31 ms
```

No change proposed. GraphQL's `products` uses the same query plus DataLoader batches, so its
cost is the same 3-4 statements per page.

## Account orders

`orders_user_idx (user_id, created_at DESC)` serves both the first page and deep keyset pages:

```
Limit (actual time=0.013..0.037 rows=21)
  ->  Incremental Sort  Sort Key: created_at DESC, id DESC  Presorted Key: created_at
        ->  Index Scan using orders_user_idx on orders o (actual rows=22)
              Index Cond: ((user_id = 1) AND (created_at <= '2026-05-19 15:13:51.95-07'))
              Filter: (ROW(created_at, id) < ROW('2026-05-19 15:13:51.95-07', 1078842))
  SubPlan: Index Scan using order_items_order_idx (loops=21)        -- item_count
Execution Time: 0.044 ms
```

**Generic plans.** psycopg switches a statement to a server-side prepared statement after 5
executions, and Postgres may then use a *generic* plan, where
`(CAST(:after_ts AS timestamptz) IS NULL OR (created_at, id) < (:after_ts, :after_id))` can't
be folded. Forcing that (`plan_cache_mode = force_generic_plan`) on page 200 of the heaviest
customer:

```
Index Scan using orders_user_idx on orders o (actual time=5.503..5.515 rows=22)
  Index Cond: (user_id = $1)
  Filter: (($2 IS NULL) OR (ROW(created_at, id) < ROW($2, $3)))
  Rows Removed by Filter: 4001
Execution Time: 5.591 ms
```

Cost grows with page depth (linear in a customer's order count). Not urgent at 4k orders.
The fix, for the commerce track: two statements (first page without the cursor predicate,
later pages with `(o.created_at, o.id) < (:after_ts, :after_id)` alone) and an index whose
order matches the sort exactly, so the row comparison becomes an index condition
(`orders (user_id, created_at DESC, id DESC)`, replacing `orders_user_idx`). Measured, same
page, still forcing the generic plan:

```
Index Scan using orders_user_created_id_idx on orders o (actual time=0.009..0.038 rows=21)
  Index Cond: ((user_id = $1) AND (ROW(created_at, id) < ROW($2, $3)))
Execution Time: 0.050 ms
```
 The same
`CAST(:x AS ...) IS NULL OR ...` pattern in `search_products` is harmless while the catalog is
small.

## Admin metrics: revenue by day

Before, 365 days: a sequential scan is right (71% of orders match), but the planner can't
estimate the number of distinct `(paid_at AT TIME ZONE 'UTC')::date` values, guesses 1.37M
groups, and picks Sort + GroupAggregate, which spills:

```
GroupAggregate (rows=365) Group Key: ((paid_at AT TIME ZONE 'UTC'))::date   -- estimated 1,367,222
  ->  Sort  Sort Method: external merge  Disk: 36232kB
        ->  Seq Scan on orders o (actual rows=1423488)  Rows Removed by Filter: 576512
Execution Time: 521.8 ms
```

After `CREATE STATISTICS orders_paid_day_stats ON ((paid_at AT TIME ZONE 'UTC')::date)` the
estimate is 718 groups, so it hashes, in parallel, from the new covering index without
touching the heap:

```
Finalize GroupAggregate (rows=365)
  ->  Gather Merge -> Partial HashAggregate  Batches: 1  Memory Usage: 97kB
        ->  Parallel Index Only Scan using orders_paid_at_idx on orders o (rows=474496 x3)
              Index Cond: ((paid_at >= ...) AND (paid_at < ...))   Heap Fetches: 0
Execution Time: 93.5 ms      (30 days: 72.5 ms -> 14.7 ms, same plan shape)
```

`orders_paid_at_idx` is partial (`WHERE paid_at IS NOT NULL`: pending and failed orders never
count as revenue) and covers `id, total_cents`, which top products uses too.

## Admin metrics: active subscriptions by day

The query joins every day to every paying interval of `subscription_events`
(`valid_from <= day_end AND (valid_to IS NULL OR valid_to > day_end)`), a nested loop of
days x intervals that no index can help:

```
Nested Loop Left Join (actual rows=10242322)  Rows Removed by Join Filter: 4356948
  ->  Function Scan on generate_series d (rows=365)
  ->  Materialize (rows=39998 loops=365)
Execution Time: 3279.4 ms (365 days), 304 ms (30 days)
```

Rewrite (for the analytics track, `app/repositories/analytics.py`): count the intervals
paying at the start of the range once, then add +1 on the day an interval starts and -1 on
the day it ends, as a running sum over the days. One pass over the intervals plus one over
the days: **43 ms for 365 days, 41 ms for 30**, and results identical to the current query
for 30, 365 and 730-day ranges on this data (day boundaries included: an interval starting
exactly at a day's end counts for that day, one ending exactly then doesn't).

```sql
WITH intervals AS (
    SELECT to_status, created_at AS valid_from,
           LEAD(created_at) OVER (PARTITION BY subscription_id ORDER BY created_at, id) AS valid_to
      FROM subscription_events
),
paying AS (SELECT valid_from, valid_to FROM intervals WHERE to_status IN ('active', 'past_due')),
days AS (
    SELECT d::date AS day, (d + interval '1 day') AT TIME ZONE 'UTC' AS day_end
      FROM generate_series(CAST(:start AS timestamp), CAST(:end AS timestamp), interval '1 day') AS d
),
base AS (  -- paying at the instant the range starts
    SELECT count(*) AS n FROM paying
     WHERE valid_from <= (SELECT min(day_end) FROM days) - interval '1 day'
       AND (valid_to IS NULL OR valid_to > (SELECT min(day_end) FROM days) - interval '1 day')
),
deltas AS (
    SELECT (valid_from - interval '1 microsecond') AT TIME ZONE 'UTC' AS at, 1 AS d FROM paying
     WHERE valid_from > (SELECT min(day_end) FROM days) - interval '1 day'
    UNION ALL
    SELECT (valid_to - interval '1 microsecond') AT TIME ZONE 'UTC', -1 FROM paying
     WHERE valid_to IS NOT NULL AND valid_to > (SELECT min(day_end) FROM days) - interval '1 day'
),
per_day AS (SELECT at::date AS day, sum(d) AS d FROM deltas GROUP BY 1)
SELECT days.day, (SELECT n FROM base) + sum(coalesce(p.d, 0)) OVER (ORDER BY days.day) AS active
  FROM days LEFT JOIN per_day p USING (day)
 ORDER BY days.day
```

## Admin metrics: top products

Before (30 days): parallel seq scans of `orders` and `order_items`, hash join, 220 ms. After,
a nested loop of two index-only scans:

```
Nested Loop (rows=71241 x3)
  ->  Parallel Index Only Scan using orders_paid_at_idx on orders o   Heap Fetches: 0
  ->  Index Only Scan using order_items_order_product_idx on order_items oi (loops=152409)  Heap Fetches: 0
Execution Time: 92.9 ms
```

At 365 days (1.4M paid orders, 2M lines) it is still 760 ms: the work is aggregating two
million lines, and `work_mem` 64MB made it slower (1.5 s: the planner dropped parallelism).
The right fix when the dashboard's yearly view matters is a daily rollup,
`daily_product_sales (day, product_id, units, orders, revenue_cents)`, maintained by the
`order.paid` / `refund.succeeded` subscribers or rebuilt for "yesterday" by a periodic job;
the dashboard then sums at most 365 x 200 rows. That's a schema change (see open questions).

## Admin metrics: funnel

365 days: 2.7M events. The CTE is scanned four times and every step sorts or hashes
`visitor_id` (text) under the database collation, with 4MB of work_mem:

```
CTE carted -> GroupAggregate -> Merge Join
                ->  Sort  Sort Key: prev.visitor_id  Sort Method: external merge  Disk: 21808kB (2.3 s)
                ->  Sort  Sort Key: e.visitor_id     Sort Method: external merge  Disk: 12472kB
Execution Time: 7260.3 ms
```

Two cheap changes, measured with identical results (532,185 / 167,220 / 35,404 / 1,441):

| Variant | 365 days |
|---|---:|
| as is | 7,063 ms |
| `SELECT visitor_id COLLATE "C" AS visitor_id ...` in `scoped` | **2,266 ms** |
| `SET LOCAL work_mem = '64MB'` for the dashboard transaction | 1,940 ms |
| both | 1,939 ms |

`COLLATE "C"` is the better default (no memory knob; visitor ids are opaque tokens, so
byte order is all the grouping needs). The 30-day funnel is ~210 ms either way (its sorts
fit in memory). Events
already have `events_name_time_idx`, which the 30-day range uses; the 365-day range rightly
seq-scans.

## Admin order search

`GET /admin/orders?q=` searches order number, customer email and name (SPEC). The obvious
query puts an OR across the join, so no trigram index can be used:

```sql
SELECT ... FROM orders o JOIN users u ON u.id = o.user_id
 WHERE (o.number ILIKE :q OR u.email::text ILIKE :q OR u.name ILIKE :q) AND (... status ...)
 ORDER BY o.created_at DESC, o.id DESC LIMIT 50
```

Its cost depends on how common the term is. For a common term it walks
`orders_created_idx` backwards and stops at 50 hits (0.7 ms). For a rare term (one
customer's email, one order number, a typo) it reads all 2M orders:

```
Parallel Hash Join  Join Filter: ((o.number ~~* '%loadd046fb.123456@%') OR ((u.email)::text ~~* ...) OR ...)
  Rows Removed by Join Filter: 666665 (x3)
  ->  Parallel Seq Scan on orders o (rows=666666 x3)
Execution Time: 644.5 ms (rare email), 634.5 ms (rare number), 560.5 ms (no match)
```

That grows linearly with the orders table. Index-driven branches fix the rare case: orders
whose number matches (`orders_number_trgm_idx`), unioned with the 50 newest orders of each
customer whose email or name matches (`users_*_trgm_idx`, then `orders_user_idx`):

```sql
WITH by_number AS (
    SELECT id, created_at FROM orders WHERE number ILIKE :q ORDER BY created_at DESC, id DESC LIMIT 50
),
by_customer AS (
    SELECT o.id, o.created_at
      FROM users u
      CROSS JOIN LATERAL (SELECT id, created_at FROM orders o
                           WHERE o.user_id = u.id AND (CAST(:status AS text) IS NULL OR o.status = :status)
                           ORDER BY created_at DESC, id DESC LIMIT 50) o
     WHERE u.email::text ILIKE :q OR u.name ILIKE :q
),
hits AS (SELECT id, created_at FROM by_number UNION SELECT id, created_at FROM by_customer)
SELECT ... FROM (SELECT id FROM hits ORDER BY created_at DESC, id DESC LIMIT 200) h
  JOIN orders o ON o.id = h.id JOIN users u ON u.id = o.user_id
 WHERE (CAST(:status AS text) IS NULL OR o.status = :status)
 ORDER BY o.created_at DESC, o.id DESC LIMIT 50
```

Rare email **5.9 ms**, a fragment of an order number **49 ms** (every number shares the
`SF-`/`LT…-` prefix, so its trigrams are unselective), no match **0.03 ms**. But a term matching 20,000 customers
costs 1.2 s this way, where the OR query took 0.7 ms. So the recommendation for the ops track
is adaptive, decided by one cheap probe:

1. A term that is a whole order number (`^SF-\d+$`): `WHERE number = :q` on the unique
   index (0.04 ms), no trigram search.
2. Otherwise count matching customers, capped:
   `SELECT count(*) FROM (SELECT 1 FROM users WHERE email::text ILIKE :q OR name ILIKE :q LIMIT 1001) t`
   (0.01-5.7 ms on this data).
3. Up to 1,000 matching customers: the index-driven query above. More than that: the matches
   are dense, so the recency walk (the OR query) finds 50 within the first few thousand rows.
4. Require at least 3 characters (trigrams need them); shorter terms only filter by status
   and date.

## /metrics: job queue gauges

`storefront_jobs` counts queued, running and dead jobs by kind on every scrape (every 15 s
per Prometheus server). Queued and running use the existing partial indexes; dead jobs had
none, so each scrape scanned all 950k mostly-succeeded jobs:

```
Parallel Seq Scan on jobs jobs_2  Filter: (status = 'dead')  Rows Removed by Filter: 316743 (x3)
Execution Time: 19.3 ms
```

With `jobs_dead_idx ON jobs (kind) WHERE status = 'dead'`: an index-only scan of the dead
jobs alone, **0.07 ms**, independent of how many jobs have ever run. The oldest-due-job query
uses `jobs_ready_idx` (0.07 ms) already. Longer term, succeeded jobs should be deleted or
moved after N days (a retention job); 950k finished rows are dead weight for the claim query's
partial index too.

## Ledger trial balance

`SELECT code, type, sum(amount_cents) FROM ledger_entries JOIN ledger_accounts ... GROUP BY`
is a parallel seq scan of 4.87M entries, 292 ms (as of a date, joining transactions: 638 ms).
A covering index `(account_id) INCLUDE (amount_cents)` didn't help: the planner kept the seq
scan (284 ms), and forcing the index-only scan was slower (428 ms). Summing every entry ever
posted is inherently O(entries). The fix is stored balances: a `ledger_account_balances
(account_id, balance_cents)` row updated in the same transaction as each posting (the ledger
is append-only, so balances only ever add), or monthly closing snapshots with only the
current month summed live. That's a schema change for the ledger track (open questions).

## Proposed DDL (for the integrator: needs a migration)

```sql
-- Revenue by day, top products: index-only range scans over paid orders.
CREATE INDEX CONCURRENTLY orders_paid_at_idx ON orders (paid_at) INCLUDE (id, total_cents)
    WHERE paid_at IS NOT NULL;
-- Lets the planner estimate the number of distinct UTC days (it guessed ~1.4M for 365).
CREATE STATISTICS orders_paid_day_stats ON ((paid_at AT TIME ZONE 'UTC')::date) FROM orders;
CREATE STATISTICS refunds_created_day_stats ON ((created_at AT TIME ZONE 'UTC')::date) FROM refunds;
-- Top products: order lines straight from the index.
CREATE INDEX CONCURRENTLY order_items_order_product_idx ON order_items (order_id)
    INCLUDE (product_id, quantity, line_total_cents);
-- /metrics: dead jobs by kind without scanning finished jobs.
CREATE INDEX CONCURRENTLY jobs_dead_idx ON jobs (kind) WHERE status = 'dead';
-- Account orders keyset (with the two-statement query): sort order matches the index.
CREATE INDEX CONCURRENTLY orders_user_created_id_idx ON orders (user_id, created_at DESC, id DESC);
-- ...after which orders_user_idx (user_id, created_at DESC) is redundant:
-- DROP INDEX CONCURRENTLY orders_user_idx;
ANALYZE orders, refunds, order_items, jobs;
```

`order_items_order_product_idx` makes `order_items_order_idx` redundant as well (same leading
column); drop it once the new one exists. In Alembic, `CREATE INDEX CONCURRENTLY` needs
`op.get_context().autocommit_block()`, since it can't run inside a transaction. On this data
`orders_paid_at_idx` took 2.0 s to build, `order_items_order_product_idx` 3.6 s and
`jobs_dead_idx` 0.08 s; built concurrently, none blocks writes.

## Query changes for other tracks

| Owner | Change | Effect at scale 2 |
|---|---|---|
| analytics | `active_subscriptions_by_day`: the deltas query above | 3,280 -> 43 ms (365 d) |
| analytics | `funnel`: `visitor_id COLLATE "C"` in `scoped` | 7,063 -> 2,266 ms (365 d) |
| analytics | (later) `daily_product_sales` rollup for top products | 760 ms -> a few ms (365 d) |
| ops | admin order search: exact-number shortcut, capped customer count, index-driven query when selective | 645 -> 6 ms (rare), 0.7 ms kept (common) |
| commerce | account orders: separate first-page / next-page statements + `orders_user_created_id_idx` | 5.6 -> 0.05 ms (page 200, generic plan) |
| ledger | stored account balances (or monthly snapshots) for the trial balance | 292 ms -> O(accounts) |
| platform (later) | a retention job for succeeded jobs | keeps `jobs` small |

## Not measured here

The k6 scenarios in `loadtest/` (README there) weren't run as part of this: k6 isn't
installed on this machine, and the admin search route doesn't exist on main yet. The plans
above are per query; the k6 thresholds are the next check once the ops track merges.
