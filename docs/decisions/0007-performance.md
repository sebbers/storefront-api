# 0007: Performance at volume: query plans, proposed indexes and rewrites

Status: proposed (stage 2, platform track). The indexes below need a migration, which this
track can't add: the DDL is collected at the end for the integrator.

## Setup

- **Data:** `scripts/load_test_data.py --scale 2`: 200,000 customers, 2,000,000 orders over two
  years (2.8M items, 2M payments, 60k refunds), 40,000 subscriptions, 4,000,000 events (800k
  of them `order_paid`, a uniform sample of paid orders), 950k jobs, 1.96M ledger transactions
  / 4.87M entries. 18.9M rows, 4.2 GB, generated in 378 s. Scale 2 is the largest I ran: a
  full regenerate stays near six minutes, and every query below already shows its asymptotic
  behaviour at this size.
- **Machine:** Apple M2 Pro (12 cores), 16 GB. **PostgreSQL 17.12** (Homebrew), the major
  version production (Fly Managed Postgres 17) and CI run, with stock settings
  (`shared_buffers` 128MB, `work_mem` 4MB, 2 parallel workers per gather). `VACUUM (ANALYZE)`
  after loading.
- **Method:** a harness runs the code's own query functions, captures every statement *with
  its bound parameters* at the DBAPI layer, and runs `EXPLAIN (ANALYZE, BUFFERS)` on exactly
  that. Times are the best of three warm runs. On main: `catalog_service.list_public_products`,
  `orders_repo.list_for_user`, every `app/repositories/analytics.py` query the dashboard runs,
  the `/metrics` job collector. Not on main yet, measured from the tracks' branches as they
  stand: the ops track's `admin_ops.search_orders` (agent/ops at e5fbc83) and the ledger
  track's `ledger.account_balances` (agent/ledger at 92d0069). If either query changes before
  it merges, re-run its rows.
- **After** = the indexes and statistics in "Proposed DDL", created in that database only,
  plus query rewrites measured on the same data and checked to return identical results (30,
  365 and 730-day ranges).

**Version history of this doc.** A first run used PostgreSQL 19.0 and an older generator that
gave `order_paid` events only to the oldest paid orders (so recent funnels had almost no last
step) and put some cancellations in the future. Everything below was re-measured on 17 with
the fixed generator. The PG 19 column in the summary is that first run, kept so the
difference is visible. None of the PG 17 plans uses anything newer than 17: the "Index
Searches" lines in the PG 19 plans (skip scan, new in 18) don't appear, and no conclusion
depended on them. Plan excerpts marked "(PG 17)" are from this run; the unmarked ones are from
the first run, and their PG 17 plans have the same node shapes (checked: revenue by day
before and after, top products after, active subscriptions, job gauges, catalog), with the PG
17 timings in the tables.

## Summary

| Query (PG 17) | Before | After | What changed | PG 19 run (before / after) |
|---|---:|---:|---|---|
| Catalog: category page (24 products + prices + first images) | 0.12 ms | 0.11 ms | nothing needed (4 queries, all index scans) | 0.15 / 0.15 |
| Catalog: search "pixel studio" | 0.36 ms | 0.38 ms | nothing needed (trigram GIN) | 0.36 / 0.35 |
| Account orders, typical customer (8 orders) | 0.03 ms | 0.02 ms | nothing needed | 0.02 / 0.02 |
| Account orders, heaviest customer (4,389 orders), page 1 | 0.04 ms | 0.03 ms | fine with custom plans | 0.04 / 0.04 |
| Account orders, heaviest customer, page 200 under a generic plan | 10.3 ms | **0.04 ms** | next-page statement without the `IS NULL OR` + `(user_id, created_at DESC, id DESC)` | 5.6 / 0.05 |
| Admin metrics: revenue by day, 30 days | 248 ms | **15 ms** | partial covering index on `paid_at` | 73 / 15 |
| Admin metrics: revenue by day, 365 days | 565 ms | **100 ms** | expression statistics (no more spilling sort) + index | 522 / 94 |
| Admin metrics: active subscriptions by day, 30 / 365 days | 309 / 3,162 ms | **46 / 51 ms** | rewrite: running sum of deltas instead of days x intervals | 304 / 3,280 -> 41 / 43 |
| Admin metrics: top products, 30 days | 461 ms | **109 ms** | covering index on `order_items (order_id)` | 220 / 93 |
| Admin metrics: top products, 365 days | 1,221 ms | 1,042 ms | needs a rollup (below) | 882 / 760 |
| Admin metrics: funnel, 30 / 365 days | 1,180 / 8,058 ms | **260 / 2,567 ms** | `COLLATE "C"` on visitor_id | 234 / 7,260 -> 210 / 2,266 (old generator) |
| Admin metrics: MRR, churn (30 d), refunds (30 d) | 12 / 39 / 3 ms | same | nothing needed | 10 / 35 / 4 |
| Admin order search (ops track's query): rare email | 13 ms | 13 ms | already index-driven | (hand-written SQL: 645 -> 6) |
| Admin order search: a whole order number | 54 ms | **0.3 ms** | exact-number shortcut on the unique index | (0.04) |
| Admin order search: number fragment / no match | 0.8 / 0.08 ms | same | nothing needed | |
| Admin order search: common name ("hopper", 10% of customers), newest first / by relevance | 780 / 1,156 ms | **~1-23 ms** newest first | adaptive: recency walk when matches are dense | (0.7) |
| `/metrics` scrape: job counts by kind and status | 24 ms | **0.15 ms** | partial index for dead jobs | 19 / 0.07 |
| Ledger trial balance (ledger track's query, 4.87M entries): all time / as of a date | 429 / 1,301 ms | 418 / 1,254 ms | needs stored balances (below) | 292 / 638 (hand-written SQL) |

The 30-day dashboard (the default view, seven queries) goes from 2.3 s to 0.49 s on PG 17
with the DDL and the two analytics rewrites; the 365-day view from about 13 s to 3.8 s. On 17,
several "before" numbers are slower than on 19 (revenue 30 d: 248 vs 73 ms; top products,
funnel), because 17 picks a parallel seq scan plus sort where 19 found a cheaper path; the
"after" plans are the same shape on both, so the DDL matters more on the version we run.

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
Index Scan using orders_user_idx on orders o (actual time=9.1..10.2 rows=21)
  Index Cond: (user_id = $1)
  Filter: (($2 IS NULL) OR (ROW(created_at, id) < ROW($2, $3)))
  Rows Removed by Filter: 4001
Execution Time: 10.26 ms           (PG 17; 5.6 ms on 19)
```

Cost grows with page depth (linear in a customer's order count). Not urgent at 4k orders.
The fix, for the commerce track: two statements (first page without the cursor predicate,
later pages with `(o.created_at, o.id) < (:after_ts, :after_id)` alone) and an index whose
order matches the sort exactly, so the row comparison becomes an index condition
(`orders (user_id, created_at DESC, id DESC)`, replacing `orders_user_idx`). Measured, same
page, still forcing the generic plan:

```
Index Scan using orders_user_created_id_idx on orders o (actual time=0.007..0.035 rows=21)
  Index Cond: ((user_id = $1) AND (ROW(created_at, id) < ROW($2, $3)))
  SubPlan 1 -> Index Only Scan using order_items_order_product_idx (loops=21)  Heap Fetches: 0
Execution Time: 0.044 ms           (PG 17)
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
Execution Time: 521.8 ms          (PG 19 run; PG 17: 565 ms, and 248 ms for 30 days)
```

After `CREATE STATISTICS orders_paid_day_stats ON ((paid_at AT TIME ZONE 'UTC')::date)` the
estimate is 718 groups, so it hashes, in parallel, from the new covering index without
touching the heap:

```
Finalize GroupAggregate (rows=365)
  ->  Gather Merge -> Partial HashAggregate  Batches: 1  Memory Usage: 97kB
        ->  Parallel Index Only Scan using orders_paid_at_idx on orders o (rows=474496 x3)
              Index Cond: ((paid_at >= ...) AND (paid_at < ...))   Heap Fetches: 0
Execution Time: 93.5 ms      (PG 17: 100 ms; 30 days 15 ms; same plan shape on both)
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
Execution Time: 3162 ms (365 days), 309 ms (30 days)      (PG 17)
```

Rewrite (for the analytics track, `app/repositories/analytics.py`): count the intervals
paying at the start of the range once, then add +1 on the day an interval starts and -1 on
the day it ends, as a running sum over the days. One pass over the intervals plus one over
the days: **51 ms for 365 days, 46 for 30** on PG 17, and results identical to the current query
for 30, 365 and 730-day ranges on this data, now with cancellations spread over two years
rather than all in the last month (day boundaries included: an interval starting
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

Before (30 days): parallel seq scans of `orders` and `order_items`, hash join, 461 ms on PG 17
(220 on 19). After,
a nested loop of two index-only scans:

```
Nested Loop (rows=71241 x3)
  ->  Parallel Index Only Scan using orders_paid_at_idx on orders o   Heap Fetches: 0
  ->  Index Only Scan using order_items_order_product_idx on order_items oi (loops=152409)  Heap Fetches: 0
Execution Time: 109 ms      (PG 17; 93 ms on 19)
```

At 365 days (1.4M paid orders, 2M lines) it is still 1,042 ms (760 on 19): the work is aggregating two
million lines, and `work_mem` 64MB made it slower (1.5 s: the planner dropped parallelism).
The right fix when the dashboard's yearly view matters is a daily rollup,
`daily_product_sales (day, product_id, units, orders, revenue_cents)`, maintained by the
`order.paid` / `refund.succeeded` subscribers or rebuilt for "yesterday" by a periodic job;
the dashboard then sums at most 365 x 200 rows. That's a schema change (see open questions).

## Admin metrics: funnel

365 days: 2.7M events. The CTE is scanned four times and every step sorts or hashes
`visitor_id` (text) under the database collation, with 4MB of work_mem, so the sorts spill
(external merge, tens of MB on disk per step). With the fixed generator the last step is no
longer nearly empty, so these numbers replace the first run's:

| Range (PG 17) | as is | `visitor_id COLLATE "C"` in `scoped` | steps (identical either way) |
|---|---:|---:|---|
| 30 days | 1,180 ms | **260 ms** | 149,210 / 7,508 / 568 / 268 |
| 365 days | 8,058 ms | **2,567 ms** | 531,889 / 167,403 / 35,446 / 18,460 |

(The first run, whose 365-day funnel ended at 1,441 paid visitors, measured 7,063 -> 2,266 ms;
the share saved is the same, about two thirds, because the cost is in the first three steps.)
`COLLATE "C"` is the right default (no memory knob; visitor ids are opaque tokens, so byte
order is all the grouping needs). `SET LOCAL work_mem = '64MB'` for the dashboard
transaction saved a further ~15% on the first run; not needed for the default 30-day view.
Events already have `events_name_time_idx`, which the 30-day range uses; the 365-day range
rightly seq-scans.

## Admin order search

Measured on the ops track's own query, `admin_ops.search_orders` from agent/ops (e5fbc83), not
on main yet, with `limit=51` (a page of 50 plus the has-more row) and no other filters. That
query already does what the first run of this doc recommended: the match is
`o.id IN (number arm UNION customer arm)`, so each arm uses its own trigram index
(`orders_number_trgm_idx`; `users_email_trgm_idx` / `users_name_trgm_idx` in a BitmapOr, then
`orders_user_idx`), never an OR across the join.

| Term (PG 17) | newest first | by relevance | plan |
|---|---:|---:|---|
| a customer's whole email (3 orders) | 13 ms | 13 ms | users trigram BitmapOr (13 ms of it: `name % :q` and `:q <% name` on a long term) |
| a whole order number (`LT…-1052779`) | 54 ms | 53 ms | `orders_number_trgm_idx`: every number shares the prefix, so its trigrams are unselective |
| a fragment of a number (`1052779`) | 0.8 ms | 0.9 ms | trigram index |
| no match | 0.08 ms | 0.08 ms | both arms empty |
| a common name, "hopper" (10% of customers, 202k orders) | 780 ms | 1,156 ms | every matching order collected, hashed, sorted (external merge), then the top 51 |

The proposed DDL doesn't change these (the ops query uses no index from it). Two changes for
the ops track, measured:

1. **A whole order number** (`^SF-\d+$`, or the load-test `LT…-n` form): `WHERE number = :q`
   on the unique index, 0.3 ms instead of 54, then skip the trigram search.
2. **Dense matches.** When the term matches many customers, collecting every matching order
   first is the cost. Probe with a capped count,
   `SELECT count(*) FROM (SELECT 1 FROM users WHERE email::text ILIKE :contains OR name ILIKE :contains LIMIT 1001) t`
   (7 ms for "hopper", 14 ms for a rare email), and above ~1,000 customers walk orders newest
   first and stop at 51 hits (the join with OR: **1 ms warm, 23 ms cold** for "hopper").
   Relevance sort on a dense term has no cheap plan: it must score every match. Either cap it
   (relevance only over the first N hits) or say in the UI that a broad term sorts by date.

Require at least 3 characters (trigrams need them); shorter terms only filter by status and
date.

## /metrics: job queue gauges

`storefront_jobs` counts queued, running and dead jobs by kind on every scrape (every 15 s
per Prometheus server). Queued and running use the existing partial indexes; dead jobs had
none, so each scrape scanned all 950k mostly-succeeded jobs:

```
Parallel Seq Scan on jobs jobs_2  Filter: (status = 'dead')  Rows Removed by Filter: 316743 (x3)
Execution Time: 19.3 ms          (both queries: 24 ms on PG 17)
```

With `jobs_dead_idx ON jobs (kind) WHERE status = 'dead'`: an index-only scan of the dead
jobs alone, **0.15 ms** for both queries on PG 17, independent of how many jobs have ever run. The oldest-due-job query
uses `jobs_ready_idx` (0.07 ms) already. Longer term, succeeded jobs should be deleted or
moved after N days (a retention job); 950k finished rows are dead weight for the claim query's
partial index too.

## Ledger trial balance

Measured on the ledger track's query, `ledger.account_balances` from agent/ledger (92d0069),
not on main yet. All time it sums `ledger_entries` per (account, currency) without touching
`ledger_transactions`: a parallel seq scan of 4.87M entries, **429 ms** on PG 17. As of a date
(`as_of` = 30 days ago) it joins `ledger_transactions` for `occurred_at`: **1,301 ms**. The
proposed DDL doesn't touch it (418 / 1,254 ms after); on the first run a covering index
`(account_id) INCLUDE (amount_cents)` didn't help either (the planner kept the seq scan, and
forcing the index-only scan was slower). Summing every entry ever posted is inherently
O(entries). The fix is stored balances: a `ledger_account_balances (account_id, currency,
balance_cents)` row updated in the same transaction as each posting (the ledger is
append-only, so balances only ever add), or monthly closing snapshots with only the current
month summed live. That's a schema change for the ledger track (open questions).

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
column); drop it once the new one exists. Both redundancy claims were checked on PG 17: with
old and new indexes present, the account-orders query (first page and the generic next-page
plan) uses `orders_user_created_id_idx`, and its `item_count` subplan, top products and the
order detail lines use `order_items_order_product_idx` as an index-only scan. In Alembic, `CREATE INDEX CONCURRENTLY` needs
`op.get_context().autocommit_block()`, since it can't run inside a transaction. On this data (PG 17)
`orders_paid_at_idx` took 1.3 s to build, `order_items_order_product_idx` 2.7 s,
`orders_user_created_id_idx` 1.6 s and `jobs_dead_idx` 0.17 s; built concurrently, none blocks writes.

## Query changes for other tracks

| Owner | Change | Effect at scale 2 |
|---|---|---|
| analytics | `active_subscriptions_by_day`: the deltas query above | 3,162 -> 51 ms (365 d) |
| analytics | `funnel`: `visitor_id COLLATE "C"` in `scoped` | 8,058 -> 2,567 ms (365 d), 1,180 -> 260 ms (30 d) |
| analytics | (later) `daily_product_sales` rollup for top products | 1,042 ms -> a few ms (365 d) |
| ops | admin order search: exact-number shortcut; recency walk when the capped customer probe says the term is dense | 54 -> 0.3 ms (whole number), 780 -> ~1-23 ms ("hopper") |
| commerce | account orders: separate first-page / next-page statements + `orders_user_created_id_idx` | 10.3 -> 0.04 ms (page 200, generic plan) |
| ledger | stored account balances (or monthly snapshots) for the trial balance | 429 / 1,301 ms -> O(accounts) |
| platform (later) | a retention job for succeeded jobs | keeps `jobs` small |

## Not measured here

The k6 scenarios in `loadtest/` (README there) have not been run, so none of their p95
thresholds has been checked against a baseline: k6 isn't installed on this machine, and the
admin order search route (`admin_search.js`) isn't on main yet. The thresholds are a starting
point taken from the per-query timings above, not measured end to end. That's the next check
once the ops track merges: run all three against a scale-2 database on PG 17 and adjust the
thresholds to the measured p95 plus headroom.
