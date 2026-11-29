# 0003: Admin order search

Status: accepted (stage 2, admin operations track)

## Context

`GET /admin/orders?q=&status=&from=&to=&sort=&direction=&after=&limit=` is the admin's
search-as-you-type box. One query string has to find an order by its number (`SF-10424`, or
just `10424`), by the customer's email (`zelda.okafor`) or by the customer's name, typos
included (`Hilda Quiglee`). It is filtered by status, kind, customer and a created-at range,
sorted by `created_at`, `total` or (when searching) relevance, and paginated with keysets, never
OFFSET. Migrations 0002/0004 already created the indexes this needs:

- `orders_number_trgm_idx` on `orders USING gin (number gin_trgm_ops)`
- `users_email_trgm_idx` on `users USING gin ((email::text) gin_trgm_ops)` (email is citext,
  so the query must say `email::text` to match the expression index)
- `users_name_trgm_idx` on `users USING gin (name gin_trgm_ops)`
- `orders_created_idx (created_at DESC, id DESC)`, `orders_status_idx (status, created_at DESC)`,
  `orders_user_idx (user_id, created_at DESC)`

The schema is fixed for this track, so the design has to use these; anything else is a
recommendation (end of this note).

## Decision

**Matching.** A row matches when the query is a substring of the number, the email or the
name (`ILIKE '%q%'`), or a fuzzy match on the name: `name % q` (trigram similarity above
`pg_trgm.similarity_threshold`, 0.3) or `q <% name` (word similarity above 0.6, so a typo in one
word of a full name still matches). All of these are GIN-trigram-indexable operators. Emails
and numbers are deliberately substring-only: fuzzy matching on them matched on the shared
domain or the `SF-` prefix and flooded the results (a search for `a_b@esc` returned `axb@esc.test`).

**Escaping.** The user's text goes through `like_escape` (`\` → `\\`, `%` → `\%`, `_` → `\_`)
and every LIKE says `ESCAPE '\'`, so `%` finds a literal percent sign instead of every order.
The query string is always a bound parameter; the fuzzy operators get the raw string.

**Shape: a UNION of per-table arms, not one OR across the join.** The obvious query,

```sql
SELECT ... FROM orders o JOIN users u ON u.id = o.user_id
 WHERE o.number ILIKE :c OR u.email::text ILIKE :c OR u.name ILIKE :c
```

cannot use any of the three indexes: an OR whose arms live on different tables of a join is a
join filter, evaluated after the join, so Postgres scans both tables (105 ms on the data below,
`Rows Removed by Join Filter: 99991`). Instead the match is

```sql
o.id IN (
    SELECT id FROM orders WHERE number ILIKE :contains ESCAPE '\'
    UNION
    SELECT mo.id FROM orders mo
     WHERE mo.user_id IN (SELECT mu.id FROM users mu
                           WHERE mu.email::text ILIKE :contains ESCAPE '\'
                              OR mu.name ILIKE :contains ESCAPE '\'
                              OR mu.name % :q OR :q <% mu.name))
```

Each arm is single-table, so the number arm is a bitmap scan of `orders_number_trgm_idx`, the
customer arm a `BitmapOr` of the two `users` trigram indexes followed by `orders_user_idx`
(or a hash join when many customers match), and the outer query joins the (small) id set back
to `orders`.

**Filters are left out when absent**, not written as `(:x IS NULL OR col = :x)`. psycopg
prepares a statement server-side after five executions and Postgres may then switch to a
generic plan, in which the `IS NULL OR` form can't use an index for either branch. The
repository assembles the WHERE from fixed fragments chosen by which filters are present;
values are always bound parameters, and the sort column and direction come from whitelists.

**Sorting and keyset pagination.** `ORDER BY <key> <dir>, o.id <dir>` and the cursor
continues with a row comparison, `(<key>, o.id) < (:after_key, :after_id)` (`>` for asc). The
id tie-break makes the order total, so rows that share a timestamp or a total (common: one
checkout transaction stamps several rows with the same `now()`) are neither repeated nor
skipped across pages, and rows inserted while someone is paging don't shift later pages
(both tested). Without a search, the default list is an index scan of `orders_created_idx`
that stops after `limit + 1` rows: page N costs the same as page 1 (0.4 ms below). The cursor
carries a tag (`orders:<sort>:<direction>`), and a cursor from another sort, direction or list
is rejected with `invalid_cursor` instead of silently returning the wrong rows.

**Relevance** (`sort=relevance`, needs `q`; an addition to the spec's `created_at|total`): an
integer score, so the keyset compares exactly. Exact number/email 3000, prefix 2000, substring
1000, plus `round(greatest(similarity(...), word_similarity(...)) * 999)` so a tier never
overlaps the next. It is computed only for matched rows (a top-N heapsort over them).

## Measurements

Postgres 19.0, a scratch copy of the schema (`storefront_test_ops_perf`, migrated to 0009,
dropped afterwards), 100,000 orders for 50,000 customers (16,000 distinct names), loaded with:

```sql
-- ~100k orders for 50k customers over two years. 40 first names x 400 last names, so about
-- 16k distinct names, a few customers each.
BEGIN;
TRUNCATE order_items, orders, products, users RESTART IDENTITY CASCADE;
ALTER SEQUENCE order_number_seq RESTART WITH 10001;
INSERT INTO users (email, password_hash, name, created_at)
SELECT format('%s.%s%s@%s', lower(f), lower(l), g, (ARRAY['example.com','mail.test','corp.example','uni.edu'])[1 + g % 4]),
       'x', f || ' ' || l, now() - make_interval(days => (g % 730))
  FROM generate_series(1, 50000) g,
       LATERAL (SELECT (ARRAY['Hilda','Bart','Zelda','Carol','Dave','Erin','Frank','Grace','Ivan','Judy',
                              'Mallory','Niaj','Olivia','Peggy','Rupert','Sybil','Trent','Victor','Walter','Yolanda',
                              'Aiko','Bruno','Chiara','Dmitri','Elif','Femi','Greta','Hamid','Ines','Jonas',
                              'Kofi','Lena','Mateo','Nadia','Oskar','Priya','Quinn','Rosa','Sanjay','Tove'])[1 + g % 40] AS f,
                       (ARRAY['Quig','Smi','Oka','Naka','Gar','Mül','Ros','Dub','Kowal','Lar',
                              'Sil','Had','Nov','Iva','Kim','Ngu','Pat','Coh','Bro','Fitz'])[1 + (g / 40) % 20]
                    || (ARRAY['ley','th','for','mura','cia','ler','si','ois','ski','sen',
                              'va','dad','ak','nova','ura','yen','el','en','wn','gerald'])[1 + (g / 800) % 20] AS l) n;
INSERT INTO products (slug, name, status) VALUES ('perf-product', 'Perf Product', 'active');
INSERT INTO orders (user_id, kind, status, subtotal_cents, total_cents, paid_at, created_at)
SELECT r.uid, 'checkout', s.status, t.total, t.total,
       CASE WHEN s.status IN ('paid','partially_refunded','refunded') THEN c.at END, c.at
  FROM generate_series(1, 100000) g
  CROSS JOIN LATERAL (SELECT 1 + (hashint4(g) & 2147483647) % 50000 AS uid) r
  CROSS JOIN LATERAL (SELECT (ARRAY['paid','paid','paid','paid','paid','paid','pending','failed','canceled','refunded'])[1 + g % 10] AS status) s
  CROSS JOIN LATERAL (SELECT (500 + (hashint4(g * 7) & 2147483647) % 20000)::bigint AS total) t
  CROSS JOIN LATERAL (SELECT now() - make_interval(secs => (hashint4(g * 13) & 2147483647) % (730 * 86400)) AS at) c;
INSERT INTO order_items (order_id, product_id, product_name, price_kind, unit_amount_cents, quantity, line_total_cents)
SELECT o.id, p.id, p.name, 'one_time', o.total_cents, 1, o.total_cents FROM orders o, products p;
COMMIT;
VACUUM ANALYZE;
```

The statements are the exact SQL `app/repositories/admin_ops.py` builds (a small harness
wrapped the session and prefixed `EXPLAIN (ANALYZE, BUFFERS)`), page size 50 (`LIMIT 51`).
"Before" is the same database with the three trigram indexes dropped; "after" with them.

| Query | Before (no trigram indexes) | After |
|---|---|---|
| number `SF-10424` | 142.1 ms, seq scans of orders and users | 0.7 ms, `orders_number_trgm_idx` + `BitmapOr` on users |
| email `zelda.okafor` | 177.8 ms, seq scan of users | 18.5 ms, `BitmapOr` + `orders_user_idx` (2,205 matches) |
| name `hilda quigley` | 194.6 ms, seq scan of users | 30.9 ms, `BitmapOr` of the trigram indexes (1,375 matches) |
| typo `Hilda Quiglee` | 180.2 ms | 24.1 ms |
| relevance `hilda quigley` | | 32.6 ms (top-N heapsort over the matches) |
| customers `q=hilda` | 106.8 ms, seq scan of users | 5.6 ms, `BitmapOr` on users |
| no search, page 1 / page N | | 0.5 ms / 0.4 ms, `orders_created_idx` |
| `status=pending` | | 0.4 ms, `orders_status_idx` + incremental sort |

### Number search, before

```
Limit  (cost=5495.70..5912.45 rows=50 width=153) (actual time=142.029..142.044 rows=11.00 loops=1)
  Buffers: shared hit=2585
  ->  Result  (cost=5495.70..5912.45 rows=50 width=153) (actual time=142.028..142.043 rows=11.00 loops=1)
        Buffers: shared hit=2585
        ->  Sort  (cost=5495.70..5495.82 rows=50 width=145) (actual time=142.013..142.014 rows=11.00 loops=1)
              Sort Key: o.created_at DESC, o.id DESC
              Sort Method: quicksort  Memory: 27kB
              Buffers: shared hit=2561
              ->  Nested Loop  (cost=5078.03..5494.29 rows=50 width=145) (actual time=141.971..142.009 rows=11.00 loops=1)
                    Buffers: shared hit=2561
                    ->  Nested Loop  (cost=5077.74..5477.20 rows=50 width=92) (actual time=141.964..141.977 rows=11.00 loops=1)
                          Buffers: shared hit=2528
                          ->  Unique  (cost=5077.45..5077.70 rows=50 width=8) (actual time=141.945..141.948 rows=11.00 loops=1)
                                Buffers: shared hit=2503
                                ->  Sort  (cost=5077.45..5077.57 rows=50 width=8) (actual time=141.944..141.946 rows=11.00 loops=1)
                                      Sort Key: orders.id
                                      Sort Method: quicksort  Memory: 25kB
                                      Buffers: shared hit=2503
                                      ->  Append  (cost=0.00..5076.04 rows=50 width=8) (actual time=0.080..141.942 rows=11.00 loops=1)
                                            Buffers: shared hit=2503
                                            ->  Seq Scan on orders  (cost=0.00..3036.00 rows=10 width=8) (actual time=0.079..18.368 rows=11.00 loops=1)
                                                  Filter: (number ~~* '%SF-10424%'::text)
                                                  Rows Removed by Filter: 99989
                                                  Buffers: shared hit=1786
                                            ->  Nested Loop  (cost=4.44..2039.79 rows=40 width=8) (actual time=123.571..123.572 rows=0.00 loops=1)
                                                  Buffers: shared hit=717
                                                  ->  Seq Scan on users mu  (cost=0.00..1717.00 rows=20 width=8) (actual time=123.571..123.571 rows=0.00 loops=1)
                                                        Filter: (((email)::text ~~* '%SF-10424%'::text) OR (name ~~* '%SF-10424%'::text) OR (name % 'SF-10424'::text) OR ('SF-10424'::text <% name))
                                                        Rows Removed by Filter: 50000
                                                        Buffers: shared hit=717
                                                  ->  Bitmap Heap Scan on orders mo  (cost=4.44..16.11 rows=3 width=16) (never executed)
                                                        Recheck Cond: (mu.id = user_id)
                                                        ->  Bitmap Index Scan on orders_user_idx  (cost=0.00..4.44 rows=3 width=0) (never executed)
                                                              Index Cond: (user_id = mu.id)
                                                              Index Searches: 0
                          ->  Index Scan using orders_pkey on orders o  (cost=0.29..7.99 rows=1 width=92) (actual time=0.002..0.002 rows=1.00 loops=11)
                                Index Cond: (id = orders.id)
                                Index Searches: 11
                                Buffers: shared hit=25
                    ->  Index Scan using users_pkey on users u  (cost=0.29..0.34 rows=1 width=49) (actual time=0.003..0.003 rows=1.00 loops=11)
                          Index Cond: (id = o.user_id)
                          Index Searches: 11
                          Buffers: shared hit=33
        SubPlan expr_1
          ->  Aggregate  (cost=8.31..8.32 rows=1 width=8) (actual time=0.002..0.002 rows=1.00 loops=11)
                Buffers: shared hit=24
                ->  Index Scan using order_items_order_idx on order_items oi  (cost=0.29..8.31 rows=1 width=4) (actual time=0.002..0.002 rows=1.00 loops=11)
                      Index Cond: (order_id = o.id)
                      Index Searches: 11
                      Buffers: shared hit=24
Planning:
  Buffers: shared hit=43
Planning Time: 0.570 ms
Execution Time: 142.070 ms
```

### Number search, after

```
Limit  (cost=1184.23..1600.98 rows=50 width=153) (actual time=0.684..0.700 rows=11.00 loops=1)
  Buffers: shared hit=204
  ->  Result  (cost=1184.23..1600.98 rows=50 width=153) (actual time=0.684..0.699 rows=11.00 loops=1)
        Buffers: shared hit=204
        ->  Sort  (cost=1184.23..1184.36 rows=50 width=145) (actual time=0.675..0.677 rows=11.00 loops=1)
              Sort Key: o.created_at DESC, o.id DESC
              Sort Method: quicksort  Memory: 27kB
              Buffers: shared hit=180
              ->  Nested Loop  (cost=766.57..1182.82 rows=50 width=145) (actual time=0.646..0.671 rows=11.00 loops=1)
                    Buffers: shared hit=180
                    ->  Nested Loop  (cost=766.28..1165.74 rows=50 width=92) (actual time=0.643..0.655 rows=11.00 loops=1)
                          Buffers: shared hit=147
                          ->  Unique  (cost=765.99..766.24 rows=50 width=8) (actual time=0.637..0.640 rows=11.00 loops=1)
                                Buffers: shared hit=122
                                ->  Sort  (cost=765.99..766.11 rows=50 width=8) (actual time=0.637..0.638 rows=11.00 loops=1)
                                      Sort Key: orders.id
                                      Sort Method: quicksort  Memory: 25kB
                                      Buffers: shared hit=122
                                      ->  Append  (cost=56.27..764.57 rows=50 width=8) (actual time=0.561..0.628 rows=11.00 loops=1)
                                            Buffers: shared hit=122
                                            ->  Bitmap Heap Scan on orders  (cost=56.27..94.15 rows=10 width=8) (actual time=0.561..0.565 rows=11.00 loops=1)
                                                  Recheck Cond: (number ~~* '%SF-10424%'::text)
                                                  Heap Blocks: exact=3
                                                  Buffers: shared hit=54
                                                  ->  Bitmap Index Scan on orders_number_trgm_idx  (cost=0.00..56.27 rows=10 width=0) (actual time=0.555..0.555 rows=11.00 loops=1)
                                                        Index Cond: (number ~~* '%SF-10424%'::text)
                                                        Index Searches: 1
                                                        Buffers: shared hit=51
                                            ->  Nested Loop  (cost=281.45..670.17 rows=40 width=8) (actual time=0.061..0.062 rows=0.00 loops=1)
                                                  Buffers: shared hit=68
                                                  ->  Bitmap Heap Scan on users mu  (cost=277.00..347.38 rows=20 width=8) (actual time=0.061..0.062 rows=0.00 loops=1)
                                                        Recheck Cond: (((email)::text ~~* '%SF-10424%'::text) OR (name ~~* '%SF-10424%'::text) OR (name % 'SF-10424'::text) OR ('SF-10424'::text <% name))
                                                        Filter: (((email)::text ~~* '%SF-10424%'::text) OR (name ~~* '%SF-10424%'::text) OR (name % 'SF-10424'::text) OR ('SF-10424'::text <% name))
                                                        Buffers: shared hit=68
                                                        ->  BitmapOr  (cost=277.00..277.00 rows=20 width=0) (actual time=0.059..0.060 rows=0.00 loops=1)
                                                              Buffers: shared hit=68
                                                              ->  Bitmap Index Scan on users_email_trgm_idx  (cost=0.00..56.27 rows=5 width=0) (actual time=0.013..0.013 rows=0.00 loops=1)
                                                                    Index Cond: ((email)::text ~~* '%SF-10424%'::text)
                                                                    Index Searches: 1
                                                                    Buffers: shared hit=13
                                                              ->  Bitmap Index Scan on users_name_trgm_idx  (cost=0.00..56.21 rows=5 width=0) (actual time=0.006..0.006 rows=0.00 loops=1)
                                                                    Index Cond: (name ~~* '%SF-10424%'::text)
                                                                    Index Searches: 1
                                                                    Buffers: shared hit=13
                                                              ->  Bitmap Index Scan on users_name_trgm_idx  (cost=0.00..82.25 rows=5 width=0) (actual time=0.023..0.023 rows=0.00 loops=1)
                                                                    Index Cond: (name % 'SF-10424'::text)
                                                                    Index Searches: 1
                                                                    Buffers: shared hit=21
                                                              ->  Bitmap Index Scan on users_name_trgm_idx  (cost=0.00..82.25 rows=5 width=0) (actual time=0.016..0.016 rows=0.00 loops=1)
                                                                    Index Cond: (name %> 'SF-10424'::text)
                                                                    Index Searches: 1
                                                                    Buffers: shared hit=21
                                                  ->  Bitmap Heap Scan on orders mo  (cost=4.44..16.11 rows=3 width=16) (never executed)
                                                        Recheck Cond: (mu.id = user_id)
                                                        ->  Bitmap Index Scan on orders_user_idx  (cost=0.00..4.44 rows=3 width=0) (never executed)
                                                              Index Cond: (user_id = mu.id)
                                                              Index Searches: 0
                          ->  Index Scan using orders_pkey on orders o  (cost=0.29..7.99 rows=1 width=92) (actual time=0.001..0.001 rows=1.00 loops=11)
                                Index Cond: (id = orders.id)
                                Index Searches: 11
                                Buffers: shared hit=25
                    ->  Index Scan using users_pkey on users u  (cost=0.29..0.34 rows=1 width=49) (actual time=0.001..0.001 rows=1.00 loops=11)
                          Index Cond: (id = o.user_id)
                          Index Searches: 11
                          Buffers: shared hit=33
        SubPlan expr_1
          ->  Aggregate  (cost=8.31..8.32 rows=1 width=8) (actual time=0.002..0.002 rows=1.00 loops=11)
                Buffers: shared hit=24
                ->  Index Scan using order_items_order_idx on order_items oi  (cost=0.29..8.31 rows=1 width=4) (actual time=0.001..0.001 rows=1.00 loops=11)
                      Index Cond: (order_id = o.id)
                      Index Searches: 11
                      Buffers: shared hit=24
Planning:
  Buffers: shared hit=48
Planning Time: 0.636 ms
Execution Time: 0.732 ms
```

### Name search, before

```
Limit  (cost=11609.96..12057.64 rows=51 width=153) (actual time=192.606..194.433 rows=51.00 loops=1)
  Buffers: shared hit=10686
  ->  Nested Loop  (cost=11609.96..47056.08 rows=4038 width=153) (actual time=192.605..194.430 rows=51.00 loops=1)
        Buffers: shared hit=10686
        ->  Gather Merge  (cost=11609.67..12069.88 rows=4038 width=92) (actual time=192.561..194.082 rows=51.00 loops=1)
              Workers Planned: 1
              Workers Launched: 1
              Buffers: shared hit=10381
              ->  Sort  (cost=10609.66..10615.60 rows=2375 width=92) (actual time=189.503..189.512 rows=285.00 loops=2)
                    Sort Key: o.created_at DESC, o.id DESC
                    Sort Method: quicksort  Memory: 97kB
                    Buffers: shared hit=10381
                    Worker 0:  Sort Method: quicksort  Memory: 102kB
                    ->  Hash Join  (cost=7947.84..10476.50 rows=2375 width=92) (actual time=186.157..189.358 rows=687.50 loops=2)
                          Hash Cond: (o.id = orders.id)
                          Buffers: shared hit=10364
                          ->  Parallel Seq Scan on orders o  (cost=0.00..2374.24 rows=58824 width=92) (actual time=0.006..1.252 rows=50000.00 loops=2)
                                Buffers: shared hit=1786
                          ->  Hash  (cost=7897.36..7897.36 rows=4038 width=8) (actual time=186.137..186.138 rows=1375.00 loops=2)
                                Buckets: 4096  Batches: 1  Memory Usage: 86kB
                                Buffers: shared hit=8578
                                ->  HashAggregate  (cost=7856.98..7897.36 rows=4038 width=8) (actual time=185.992..186.070 rows=1375.00 loops=2)
                                      Group Key: orders.id
                                      Batches: 1  Memory Usage: 217kB
                                      Buffers: shared hit=8578
                                      Worker 0:  Batches: 1  Memory Usage: 217kB
                                      ->  Append  (cost=0.00..7846.89 rows=4038 width=8) (actual time=178.737..185.822 rows=1375.00 loops=2)
                                            Buffers: shared hit=8578
                                            ->  Seq Scan on orders  (cost=0.00..3036.00 rows=10 width=8) (actual time=31.455..31.455 rows=0.00 loops=2)
                                                  Filter: (number ~~* '%hilda quigley%'::text)
                                                  Rows Removed by Filter: 100000
                                                  Buffers: shared hit=3572
                                            ->  Hash Join  (cost=1742.17..4790.70 rows=4028 width=8) (actual time=147.281..154.314 rows=1375.00 loops=2)
                                                  Hash Cond: (mo.user_id = mu.id)
                                                  Buffers: shared hit=5006
                                                  ->  Seq Scan on orders mo  (cost=0.00..2786.00 rows=100000 width=16) (actual time=0.021..2.757 rows=100000.00 loops=2)
                                                        Buffers: shared hit=3572
                                                  ->  Hash  (cost=1717.00..1717.00 rows=2014 width=8) (actual time=147.244..147.244 rows=691.00 loops=2)
                                                        Buckets: 2048  Batches: 1  Memory Usage: 43kB
                                                        Buffers: shared hit=1434
                                                        ->  Seq Scan on users mu  (cost=0.00..1717.00 rows=2014 width=8) (actual time=0.031..147.151 rows=691.00 loops=2)
                                                              Filter: (((email)::text ~~* '%hilda quigley%'::text) OR (name ~~* '%hilda quigley%'::text) OR (name % 'hilda quigley'::text) OR ('hilda quigley'::text <% name))
                                                              Rows Removed by Filter: 49309
                                                              Buffers: shared hit=1434
        ->  Index Scan using users_pkey on users u  (cost=0.29..0.34 rows=1 width=49) (actual time=0.002..0.002 rows=1.00 loops=51)
              Index Cond: (id = o.user_id)
              Index Searches: 51
              Buffers: shared hit=152
        SubPlan expr_1
          ->  Aggregate  (cost=8.31..8.32 rows=1 width=8) (actual time=0.004..0.004 rows=1.00 loops=51)
                Buffers: shared hit=153
                ->  Index Scan using order_items_order_idx on order_items oi  (cost=0.29..8.31 rows=1 width=4) (actual time=0.004..0.004 rows=1.00 loops=51)
                      Index Cond: (order_id = o.id)
                      Index Searches: 51
                      Buffers: shared hit=153
Planning:
  Buffers: shared hit=425
Planning Time: 4.892 ms
Execution Time: 194.561 ms
```

### Name search, after

```
Limit  (cost=8214.77..8662.46 rows=51 width=153) (actual time=28.685..30.506 rows=51.00 loops=1)
  Buffers: shared hit=7434
  ->  Nested Loop  (cost=8214.77..43660.90 rows=4038 width=153) (actual time=28.684..30.503 rows=51.00 loops=1)
        Buffers: shared hit=7434
        ->  Gather Merge  (cost=8214.48..8674.70 rows=4038 width=92) (actual time=28.646..30.130 rows=51.00 loops=1)
              Workers Planned: 1
              Workers Launched: 1
              Buffers: shared hit=7129
              ->  Sort  (cost=7214.47..7220.41 rows=2375 width=92) (actual time=25.437..25.446 rows=287.00 loops=2)
                    Sort Key: o.created_at DESC, o.id DESC
                    Sort Method: quicksort  Memory: 109kB
                    Buffers: shared hit=7129
                    Worker 0:  Sort Method: quicksort  Memory: 91kB
                    ->  Hash Join  (cost=4552.65..7081.31 rows=2375 width=92) (actual time=21.916..25.280 rows=687.50 loops=2)
                          Hash Cond: (o.id = orders.id)
                          Buffers: shared hit=7112
                          ->  Parallel Seq Scan on orders o  (cost=0.00..2374.24 rows=58824 width=92) (actual time=0.007..1.336 rows=50000.00 loops=2)
                                Buffers: shared hit=1786
                          ->  Hash  (cost=4502.18..4502.18 rows=4038 width=8) (actual time=21.892..21.893 rows=1375.00 loops=2)
                                Buckets: 4096  Batches: 1  Memory Usage: 86kB
                                Buffers: shared hit=5326
                                ->  HashAggregate  (cost=4461.80..4502.18 rows=4038 width=8) (actual time=21.733..21.821 rows=1375.00 loops=2)
                                      Group Key: orders.id
                                      Batches: 1  Memory Usage: 217kB
                                      Buffers: shared hit=5326
                                      Worker 0:  Batches: 1  Memory Usage: 217kB
                                      ->  Append  (cost=99.68..4451.70 rows=4038 width=8) (actual time=12.466..21.548 rows=1375.00 loops=2)
                                            Buffers: shared hit=5326
                                            ->  Bitmap Heap Scan on orders  (cost=99.68..137.57 rows=10 width=8) (actual time=0.061..0.061 rows=0.00 loops=2)
                                                  Recheck Cond: (number ~~* '%hilda quigley%'::text)
                                                  Buffers: shared hit=46
                                                  ->  Bitmap Index Scan on orders_number_trgm_idx  (cost=0.00..99.68 rows=10 width=0) (actual time=0.040..0.040 rows=0.00 loops=2)
                                                        Index Cond: (number ~~* '%hilda quigley%'::text)
                                                        Index Searches: 2
                                                        Buffers: shared hit=46
                                            ->  Hash Join  (cost=1245.43..4293.95 rows=4028 width=8) (actual time=12.404..21.426 rows=1375.00 loops=2)
                                                  Hash Cond: (mo.user_id = mu.id)
                                                  Buffers: shared hit=5280
                                                  ->  Seq Scan on orders mo  (cost=0.00..2786.00 rows=100000 width=16) (actual time=0.004..4.599 rows=100000.00 loops=2)
                                                        Buffers: shared hit=3572
                                                  ->  Hash  (cost=1220.25..1220.25 rows=2014 width=8) (actual time=12.381..12.382 rows=691.00 loops=2)
                                                        Buckets: 2048  Batches: 1  Memory Usage: 43kB
                                                        Buffers: shared hit=1708
                                                        ->  Bitmap Heap Scan on users mu  (cost=462.65..1220.25 rows=2014 width=8) (actual time=3.024..12.306 rows=691.00 loops=2)
                                                              Recheck Cond: (((email)::text ~~* '%hilda quigley%'::text) OR (name ~~* '%hilda quigley%'::text) OR (name % 'hilda quigley'::text) OR ('hilda quigley'::text <% name))
                                                              Rows Removed by Index Recheck: 1083
                                                              Filter: (((email)::text ~~* '%hilda quigley%'::text) OR (name ~~* '%hilda quigley%'::text) OR (name % 'hilda quigley'::text) OR ('hilda quigley'::text <% name))
                                                              Heap Blocks: exact=717
                                                              Buffers: shared hit=1708
                                                              Worker 0:  Heap Blocks: exact=717
                                                              ->  BitmapOr  (cost=462.65..462.65 rows=2030 width=0) (actual time=2.932..2.932 rows=0.00 loops=2)
                                                                    Buffers: shared hit=274
                                                                    ->  Bitmap Index Scan on users_email_trgm_idx  (cost=0.00..99.71 rows=5 width=0) (actual time=0.336..0.336 rows=3.00 loops=2)
                                                                          Index Cond: ((email)::text ~~* '%hilda quigley%'::text)
                                                                          Index Searches: 2
                                                                          Buffers: shared hit=58
                                                                    ->  Bitmap Index Scan on users_name_trgm_idx  (cost=0.00..99.60 rows=5 width=0) (actual time=0.353..0.353 rows=3.00 loops=2)
                                                                          Index Cond: (name ~~* '%hilda quigley%'::text)
                                                                          Index Searches: 2
                                                                          Buffers: shared hit=58
                                                                    ->  Bitmap Index Scan on users_name_trgm_idx  (cost=0.00..133.19 rows=1515 width=0) (actual time=1.541..1.541 rows=1774.00 loops=2)
                                                                          Index Cond: (name % 'hilda quigley'::text)
                                                                          Index Searches: 2
                                                                          Buffers: shared hit=78
                                                                    ->  Bitmap Index Scan on users_name_trgm_idx  (cost=0.00..128.14 rows=505 width=0) (actual time=0.700..0.700 rows=74.00 loops=2)
                                                                          Index Cond: (name %> 'hilda quigley'::text)
                                                                          Index Searches: 2
                                                                          Buffers: shared hit=80
        ->  Index Scan using users_pkey on users u  (cost=0.29..0.34 rows=1 width=49) (actual time=0.002..0.002 rows=1.00 loops=51)
              Index Cond: (id = o.user_id)
              Index Searches: 51
              Buffers: shared hit=152
        SubPlan expr_1
          ->  Aggregate  (cost=8.31..8.32 rows=1 width=8) (actual time=0.004..0.005 rows=1.00 loops=51)
                Buffers: shared hit=153
                ->  Index Scan using order_items_order_idx on order_items oi  (cost=0.29..8.31 rows=1 width=4) (actual time=0.004..0.004 rows=1.00 loops=51)
                      Index Cond: (order_id = o.id)
                      Index Searches: 51
                      Buffers: shared hit=153
Planning:
  Buffers: shared hit=486 read=1
Planning Time: 5.193 ms
Execution Time: 30.926 ms
```

### Email search, after (key lines)

```
Limit  (cost=1357.84..1774.59 rows=50 width=153) (actual time=18.225..18.408 rows=51.00 loops=1)
              Sort Key: o.created_at DESC, o.id DESC
              Sort Method: top-N heapsort  Memory: 47kB
                                      Sort Key: orders.id
                                      Sort Method: quicksort  Memory: 97kB
                                            ->  Bitmap Heap Scan on orders  (cost=91.00..128.88 rows=10 width=8) (actual time=0.021..0.021 rows=0.00 loops=1)
                                                  ->  Bitmap Index Scan on orders_number_trgm_idx  (cost=0.00..91.00 rows=10 width=0) (actual time=0.012..0.012 rows=0.00 loops=1)
                                                  ->  Bitmap Heap Scan on users mu  (cost=415.88..486.26 rows=20 width=8) (actual time=2.030..9.433 rows=1104.00 loops=1)
                                                        ->  BitmapOr  (cost=415.88..415.88 rows=20 width=0) (actual time=1.937..1.938 rows=0.00 loops=1)
                                                              ->  Bitmap Index Scan on users_email_trgm_idx  (cost=0.00..91.03 rows=5 width=0) (actual time=0.202..0.202 rows=4.00 loops=1)
                                                              ->  Bitmap Index Scan on users_name_trgm_idx  (cost=0.00..90.93 rows=5 width=0) (actual time=0.188..0.188 rows=4.00 loops=1)
                                                              ->  Bitmap Index Scan on users_name_trgm_idx  (cost=0.00..116.96 rows=5 width=0) (actual time=1.151..1.151 rows=1811.00 loops=1)
                                                              ->  Bitmap Index Scan on users_name_trgm_idx  (cost=0.00..116.96 rows=5 width=0) (actual time=0.396..0.396 rows=137.00 loops=1)
                                                  ->  Bitmap Heap Scan on orders mo  (cost=4.44..16.11 rows=3 width=16) (actual time=0.002..0.003 rows=2.00 loops=1104)
                                                        ->  Bitmap Index Scan on orders_user_idx  (cost=0.00..4.44 rows=3 width=0) (actual time=0.002..0.002 rows=2.00 loops=1104)
                          ->  Index Scan using orders_pkey on orders o  (cost=0.29..7.99 rows=1 width=92) (actual time=0.001..0.001 rows=1.00 loops=2205)
                    ->  Index Scan using users_pkey on users u  (cost=0.29..0.34 rows=1 width=49) (actual time=0.001..0.001 rows=1.00 loops=2205)
                ->  Index Scan using order_items_order_idx on order_items oi  (cost=0.29..8.31 rows=1 width=4) (actual time=0.003..0.003 rows=1.00 loops=51)
Execution Time: 18.464 ms
```

### Default list, page 1 and page N (key lines)

```
Limit  (cost=0.72..438.40 rows=51 width=153) (actual time=0.139..0.484 rows=51.00 loops=1)
        ->  Index Scan using orders_created_idx on orders o  (cost=0.42..10748.42 rows=100000 width=92) (actual time=0.008..0.040 rows=51.00 loops=1)
              ->  Index Scan using users_pkey on users u  (cost=0.29..0.34 rows=1 width=49) (actual time=0.002..0.002 rows=1.00 loops=51)
                ->  Index Scan using order_items_order_idx on order_items oi  (cost=0.29..8.31 rows=1 width=4) (actual time=0.004..0.004 rows=1.00 loops=51)
Execution Time: 0.504 ms

Limit  (cost=0.71..464.23 rows=51 width=153) (actual time=0.024..0.345 rows=51.00 loops=1)
        ->  Index Scan using orders_created_idx on orders o  (cost=0.42..8116.77 rows=25163 width=92) (actual time=0.010..0.043 rows=51.00 loops=1)
        ->  Index Scan using users_pkey on users u  (cost=0.29..0.44 rows=1 width=49) (actual time=0.002..0.002 rows=1.00 loops=51)
                ->  Index Scan using order_items_order_idx on order_items oi  (cost=0.29..8.31 rows=1 width=4) (actual time=0.003..0.004 rows=1.00 loops=51)
Execution Time: 0.378 ms
```

## What still scans, and the index that would fix it

These need a migration, which this track can't add:

1. **`sort=total`**: no index on `total_cents`, so it is a seq scan of orders plus a top-N
   heapsort, 48 ms at 100k rows and linear in the table:

   ```
   Limit  (cost=8226.73..8651.82 rows=51 width=153) (actual time=47.827..48.011 rows=51.00 loops=1)
                 Sort Key: o.total_cents DESC, o.id DESC
                 Sort Method: top-N heapsort  Memory: 47kB
                 ->  Hash Join  (cost=1842.00..4890.52 rows=100000 width=145) (actual time=6.552..30.759 rows=100000.00 loops=1)
                       ->  Seq Scan on orders o  (cost=0.00..2786.00 rows=100000 width=92) (actual time=0.003..3.054 rows=100000.00 loops=1)
                             ->  Seq Scan on users u  (cost=0.00..1217.00 rows=50000 width=49) (actual time=0.002..2.588 rows=50000.00 loops=1)
                   ->  Index Scan using order_items_order_idx on order_items oi  (cost=0.29..8.31 rows=1 width=4) (actual time=0.003..0.003 rows=1.00 loops=51)
   Execution Time: 48.042 ms
   ```

   ```sql
   CREATE INDEX CONCURRENTLY orders_total_idx ON orders (total_cents DESC, id DESC);
   ```

   Tried on the scratch database: an index scan of `orders_total_idx`, 0.8 ms.

2. **Customer list without a search** (`GET /admin/customers`, newest first): a seq scan of
   users plus a top-N sort, 8.6 ms at 50k users.

   ```sql
   CREATE INDEX CONCURRENTLY users_created_idx ON users (created_at DESC, id DESC);
   ```

   Tried on the scratch database: an index scan, 0.6 ms.

3. **Queries shorter than three characters** (`q=ki`): a trigram index can't serve
   `ILIKE '%ki%'` (no complete trigram to look up), so both tables are scanned, 128 ms. No index
   fixes this; the frontend should start searching at three characters (debounced), which is
   what search-as-you-type does anyway. The API still answers shorter queries correctly.

4. **Status filter with the id tie-break**: `orders_status_idx (status, created_at DESC)` is
   used, with an incremental sort for the `id` tie-break among equal timestamps. Cheap today;
   `CREATE INDEX CONCURRENTLY orders_status_created_idx ON orders (status, created_at DESC, id DESC)`
   would make it a pure index scan (and could replace `orders_status_idx`).

5. **Broad name searches** join back to `orders` with a hash join over a parallel seq scan
   of orders once a few thousand orders match (`hilda quigley` matches 1,375 here). That stays
   in the tens of milliseconds at 100k orders; at millions, the outer join would want the
   matched ids first (it already uses `orders_pkey` when the match set is small, as in the
   email case). Relevance sorting can't use an index at all; it is bounded by the match set.

6. **Order timeline**: the detail view finds webhook events by `payload->'data'->'object'->>'id'`
   (indexed by `webhook_events_object_id_idx`), matching three kinds of object id: the order's
   PaymentIntents (`payment_intent.*`), its refunds' `provider_refund_id` (`refund.created`,
   `refund.updated`, `refund.failed` carry the `re_...` id) and the charge ids recorded by the
   `payment.refund_reported` audit row (`charge.refunded` carries the `ch_...` id). A
   `charge.refunded` event that was never processed against a known payment has no such audit
   row and is missed; matching it by `data.object.payment_intent` would need
   `CREATE INDEX CONCURRENTLY webhook_events_payment_intent_idx ON webhook_events ((payload->'data'->'object'->>'payment_intent'));`
   (the refund's own row and audit rows are on the timeline either way).

## Consequences

- Search results are a superset of exact matches: a common first name fuzzy-matches many
  customers. `sort=relevance` puts exact and prefix hits first; the default stays newest-first,
  which is what the order list shows when the box is empty.
- `pg_trgm.similarity_threshold` (0.3) and `word_similarity_threshold` (0.6) are the server
  defaults; tuning them per session would need a `SET` before the query, which we don't do.
