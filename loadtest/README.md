# Load tests (k6)

Three scenarios against a running API, each with p95 latency thresholds that fail the run
(`k6` exits non-zero) when they're missed:

| Script | What it does | Thresholds (p95) |
|---|---|---|
| `browse.js` | Anonymous shoppers: categories, 1-3 pages of a category, a product page, a search. Ramps to 50 VUs. | categories 100ms, products 150ms, search 250ms, product 100ms |
| `checkout.js` | Signed-in customers at 5 checkouts/s: add to cart, quote, `POST /checkout` (idempotency key), then the fake provider's signed `payment_intent.succeeded` webhook, then poll until the worker marks the order paid. | add 200ms, quote 250ms, checkout 500ms, webhook 150ms, webhook-to-paid 5s, zero unpaid orders |
| `admin_search.js` | 5 admins: recent orders, search by order number / email / name with a status filter, the metrics dashboard now and then. | recent 150ms, search 300ms, metrics 1.5s |

All three also require `http_req_failed < 1%` and `checks > 99%`.

## Run

1. A database with volume. Use a separate database, never your dev one:

   ```sh
   createdb -p 5433 storefront_perf
   DATABASE_URL=postgresql+psycopg://localhost:5433/storefront_perf uv run alembic upgrade head
   DATABASE_URL=postgresql+psycopg://localhost:5433/storefront_perf uv run python -m scripts.load_test_data --scale 1
   ```

   It prints a run tag (`For k6: RUN=3fa9c1`). Customers are `load<RUN>.<n>@example.test`, the
   admin is `load<RUN>@admin.load.test`, all with password `load-test-password`.

2. The API and a worker on that database, with the fake payment provider. `TRUST_PROXY=true`
   lets each k6 VU present its own client IP (`X-Forwarded-For`), so the per-IP login rate
   limit applies per simulated user, not to the whole test. Never set it like this in
   production unless a proxy you control overwrites that header.

   ```sh
   export DATABASE_URL=postgresql+psycopg://localhost:5433/storefront_perf PAYMENT_PROVIDER=fake TRUST_PROXY=true LOG_LEVEL=WARNING
   uv run uvicorn app.main:app --port 8000 --workers 1 &
   uv run python -m app.jobs.worker &
   ```

   One API process keeps the fake provider's in-memory intents in one place (the checkout
   script derives the intent id from the client secret). With Stripe test mode instead, drop
   the webhook step: Stripe sends it.

3. k6 (`brew install k6`):

   ```sh
   k6 run loadtest/browse.js
   RUN=3fa9c1 k6 run loadtest/checkout.js
   RUN=3fa9c1 k6 run loadtest/admin_search.js
   ```

   Options: `BASE_URL` (default `http://localhost:8000`), `RUN`, `CUSTOMERS` (how many load
   customers exist, default 100000), `PASSWORD`, `FAKE_WEBHOOK_SECRET` (must match the API's).
   Scale with k6's own flags, e.g. `k6 run --vus 200 --duration 5m loadtest/browse.js`.

While a test runs, `GET /metrics` (on the API in dev; on the private port 9091 in prod) shows request latency by route template and the job queue
lag (`storefront_jobs_oldest_queued_age_seconds`): the checkout scenario's time-to-paid is
mostly that lag, so it tells you when one worker is no longer enough.

## Notes

- `admin_search.js` needs the admin order search (`GET /api/v1/admin/orders?q=&status=`), which
  the ops track is adding; the catalog, cart, checkout and webhook routes the other two use are
  on main.
- The thresholds are for one laptop-class machine with the database local; set them from a
  baseline run on the target environment, not from these numbers.
- See `docs/decisions/0007-performance.md` for the query plans behind these routes and the
  indexes proposed for them.
