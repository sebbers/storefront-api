# Storefront: Spec

A storefront for selling digital products (software with license keys, downloads) and
subscriptions. One merchant (me), many customers. Built to be used and to be read: the
repository is the portfolio piece.

"Storefront" is a working name. Rename before the repo goes public.

## Ground rules

- **Written from scratch.** The domain comes from what I know about selling software online.
  No code, schema, names, copy or documents from any employer's codebase. Agents working in
  this repo never read other local projects.
- **Money is integer cents** (`bigint`), with a `currency` column (`char(3)`, `USD` only in v1).
  No floats anywhere: Python uses `int`, JSON sends integers, the frontend formats.
- **Postgres enforces the rules** it can: NOT NULL, CHECK, UNIQUE, foreign keys, partial
  unique indexes, exclusion constraints. Application code is the second line of defence, not
  the first.
- **Every write that touches money happens in one database transaction** and is idempotent:
  retrying it (client retry, webhook redelivery, job rerun) produces the same result once.
- **We own billing state.** Stripe (and later PayPal) only move money. Subscriptions,
  renewals, retries, discounts and tax live in our database and our code. This is harder than
  using Stripe Billing, and that is the point.

## Scope

**In v1:** catalog, accounts, cart, one-time checkout with Stripe, orders, license key
delivery, downloads, refunds, subscriptions with our own renewal engine and failed-payment
retries, discount codes, single-use redeem codes, sales tax, admin console, metrics dashboard.

**Later:** PayPal as a second provider, plan upgrades with proration, outbound webhooks for
customers, multi-currency.

**Never:** multi-tenant (many merchants), inventory for physical goods, shipping.

---

## Stack

| Concern | Choice | Notes |
|---|---|---|
| Language | Python 3.13 | Type hints everywhere; `mypy --strict` on `app/domain` |
| Packages | `uv` | One `pyproject.toml`, lockfile committed |
| Web | FastAPI + Pydantic v2 | **Sync** route handlers (`def`, not `async def`) in v1. Locking and transactions are the hard part; async sessions add failure modes on top. Converting one router to async is a Phase 8 exercise |
| DB access | SQLAlchemy 2.0 + psycopg 3 | ORM-mapped classes for plain CRUD. Explicit `select()` / `text()` for checkout, refunds, renewals and reports, so the SQL is visible |
| Migrations | Alembic | Migrations hand-written with `op.execute("...SQL...")`. No autogenerate until Phase 5 |
| Database | PostgreSQL 19 | Extensions: `citext`, `pg_trgm`, `btree_gist` |
| Jobs | Our own Postgres-backed queue | `FOR UPDATE SKIP LOCKED`. No Redis, no Celery |
| Payments | `stripe` Python SDK, Payment Element on the frontend | Stripe CLI to forward webhooks locally |
| Email | Mailpit locally, Resend or Postmark in production | Sent only from the job queue |
| Auth | Server-side sessions in Postgres, `argon2-cffi` | httpOnly, Secure, SameSite=Lax cookie. No JWT |
| Logging | `structlog`, JSON in production | Request id on every line |
| Tests | `pytest`, real Postgres in Docker | No SQLite, no DB mocks |
| Lint / types | `ruff`, `mypy` | |
| Frontend | Next.js (App Router) + TypeScript + Tailwind | See Frontend below |
| API types | `openapi-typescript` + `openapi-fetch` | Frontend types generated from FastAPI's OpenAPI schema |
| CI | GitHub Actions | lint, types, migrations up/down, tests, frontend build |
| Hosting | Fly.io (API, worker, web) + managed Postgres (Neon or Fly) | One live demo with Stripe in test mode |

---

## Backend

### Layout

```
backend/
  app/
    main.py              FastAPI app, middleware, router registration
    config.py            pydantic-settings; every env var is declared here
    db.py                engine, session factory, transaction() helper
    auth/                sessions, password hashing, dependencies (current_user, require_admin)
    domain/              PURE logic, no DB, no HTTP: money, pricing, discounts, tax math,
                         state machines, renewal schedule. Unit tested in isolation.
    repositories/        SQL lives here, one module per aggregate (orders.py, subscriptions.py…)
    services/            use cases that open a transaction and call repositories + providers
                         (checkout.py, refunds.py, renewals.py, redemptions.py)
    payments/            PaymentProvider protocol; stripe_provider.py; fake_provider.py (tests)
    api/
      public/            catalog, cart, checkout
      account/           me, orders, subscriptions, payment methods, redeem
      admin/             everything under /admin
      webhooks/          /webhooks/stripe (later /webhooks/paypal)
    jobs/                queue (enqueue, claim, complete, fail), worker loop, handlers
    emails/              templates + render functions
  migrations/            Alembic, hand-written SQL
  scripts/               seed.py (demo data), load_test_data.py (1M rows for Phase 8)
  tests/
    unit/                domain/ tests, no DB
    integration/         repositories + services against real Postgres
    api/                 HTTP tests through FastAPI's TestClient
    concurrency/         races with real parallel connections
```

**The layering rule:** `api` calls `services`; `services` own the transaction and call
`repositories`, `domain` and `payments`; `repositories` only run SQL; `domain` imports nothing
from the app. A route handler never writes SQL.

### Data model

Described in prose on purpose: the DDL is written by hand (see ROADMAP). Every table has
`id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY` and `created_at timestamptz NOT NULL
DEFAULT now()`. Mutable tables also have `updated_at`. Public-facing identifiers (order
numbers, URLs) are never the raw id.

#### Accounts

| Table | Key columns and rules |
|---|---|
| `users` | `email citext UNIQUE NOT NULL`, `password_hash`, `name`, `role` (customer / admin, CHECK), `email_verified_at`, `stripe_customer_id UNIQUE` (nullable) |
| `sessions` | `token_hash` UNIQUE (store a hash, never the token), `user_id` FK, `expires_at`, `last_seen_at`, `ip`, `user_agent` |
| `auth_tokens` | One table for email verification, password reset and email change: `purpose` (CHECK), `token_hash` UNIQUE, `user_id`, `new_email` (email change only), `expires_at`, `used_at` |
| `login_attempts` | `email`, `ip`, `succeeded`, `created_at`. Index on `(email, created_at)` and `(ip, created_at)` for "5 failures in 15 minutes" lockout |

#### Catalog

| Table | Key columns and rules |
|---|---|
| `categories` | `slug UNIQUE`, `name`, `position` |
| `products` | `slug UNIQUE`, `name`, `description` (markdown), `status` (draft / active / archived), `category_id` FK, `delivers_license_key bool`, `download_url` (nullable) |
| `product_images` | `product_id` FK ON DELETE CASCADE, `url`, `alt`, `position`; UNIQUE `(product_id, position)` |
| `prices` | `product_id` FK, `amount_cents bigint CHECK (>= 0)`, `currency`, `kind` (one_time / recurring), `interval` (month / year, NULL for one_time), `interval_count`, `trial_days`, `active`. CHECK: recurring ⇔ interval is set. **Prices are immutable:** changing a price means a new row and deactivating the old one, so old orders and subscriptions keep pointing at what was actually charged |
| `license_keys` | `product_id` FK, `key UNIQUE`, `order_item_id` FK (NULL until assigned), `assigned_at`, `revoked_at`. A pool loaded by the admin. Partial index on `product_id WHERE order_item_id IS NULL` for fast "next free key" |

#### Buying

| Table | Key columns and rules |
|---|---|
| `carts` | `user_id` FK (nullable for guests), `token_hash` (guest cookie), `status` (open / converted / abandoned) |
| `cart_items` | `cart_id` FK, `price_id` FK, `quantity CHECK (> 0)`, UNIQUE `(cart_id, price_id)` |
| `orders` | `number` UNIQUE (human readable, e.g. `SF-10042`), `user_id` FK, `kind` (checkout / renewal / redemption), `status` (pending / paid / failed / canceled / partially_refunded / refunded), `subtotal_cents`, `discount_cents`, `tax_cents`, `total_cents`, CHECK `total = subtotal - discount + tax`, `subscription_id` FK (renewals), `billing_address jsonb` (snapshot), `paid_at` |
| `order_items` | `order_id` FK, `product_id`, `price_id`, **snapshots** of `product_name`, `unit_amount_cents`, `quantity`, `discount_cents`, `tax_cents`, `line_total_cents`. A renamed product or new price never rewrites history |
| `payments` | `order_id` FK, `provider` (stripe / paypal), `provider_payment_id`, UNIQUE `(provider, provider_payment_id)`, `amount_cents`, `status` (requires_action / processing / succeeded / failed / canceled), `failure_code`, `failure_message` |
| `refunds` | `payment_id` FK, `amount_cents CHECK (> 0)`, `reason`, `status` (pending / succeeded / failed), `provider_refund_id` UNIQUE, `created_by` FK users. Rule: the sum of non-failed refunds never exceeds the payment (enforced in the service with a row lock; see Correctness) |
| `payment_methods` | `user_id` FK, `provider`, `provider_payment_method_id` UNIQUE, `brand`, `last4`, `exp_month`, `exp_year`, `is_default`. Partial UNIQUE index: one default per user |
| `idempotency_keys` | `key`, `user_id`, `endpoint`, `request_hash`, `status` (in_progress / completed), `response_code`, `response_body jsonb`, `expires_at`; UNIQUE `(user_id, endpoint, key)` |

#### Subscriptions

| Table | Key columns and rules |
|---|---|
| `subscriptions` | `user_id` FK, `price_id` FK, `status` (trialing / active / past_due / canceled / incomplete), `current_period_start`, `current_period_end`, `cancel_at_period_end bool`, `canceled_at`, `ended_at`, `payment_method_id` FK, `discount_id` FK + `discount_periods_remaining`. Partial UNIQUE index: one live subscription per user per product (`WHERE status IN ('trialing','active','past_due')`) |
| `subscription_events` | Append-only history: `subscription_id`, `from_status`, `to_status`, `reason`, `order_id`. Every status change writes a row in the same transaction |

#### Promotions

| Table | Key columns and rules |
|---|---|
| `discounts` | `code citext UNIQUE`, `kind` (percent / amount), `percent_off` (1–100) or `amount_off_cents`, CHECK exactly one is set, `starts_at`, `ends_at`, `max_redemptions`, `redemption_count`, CHECK `redemption_count <= max_redemptions`, `per_customer_limit`, `min_subtotal_cents`, `duration` (once / repeating / forever) + `duration_periods`, `active` |
| `discount_products` | `(discount_id, product_id)` primary key. No rows = applies to everything |
| `discount_redemptions` | `discount_id`, `user_id`, `order_id`; UNIQUE `(discount_id, order_id)` |
| `redeem_codes` | Single-use codes sold through resellers or given away: `code UNIQUE`, `price_id` FK, `batch` (label), `redeemed_by` FK, `redeemed_at`, `order_id` FK |

#### Tax

| Table | Key columns and rules |
|---|---|
| `tax_rates` | `country`, `region` (state), `jurisdiction` (free text, e.g. a district), `rate_bps int` (basis points: 7.25% = 725), `effective daterange`. **Exclusion constraint** (btree_gist): no two rows for the same jurisdiction with overlapping date ranges |
| `tax_lookups` | Cache of address → jurisdiction results from an external rate service: `address_hash UNIQUE`, `jurisdiction`, `rate_bps`, `source`, `fetched_at` |

Orders store the rate and jurisdiction they used (on `order_items` and a `tax_detail jsonb`
snapshot), never a reference that could change later.

#### Infrastructure

| Table | Key columns and rules |
|---|---|
| `webhook_events` | `provider`, `event_id`, UNIQUE `(provider, event_id)`, `type`, `payload jsonb`, `received_at`, `processed_at`, `attempts`, `last_error` |
| `jobs` | `kind`, `payload jsonb`, `dedupe_key` (UNIQUE where not null), `status` (queued / running / succeeded / failed / dead), `run_at`, `attempts`, `max_attempts`, `locked_by`, `locked_until`, `last_error`. Partial index on `run_at WHERE status = 'queued'` |
| `audit_log` | `actor_id` (nullable for system), `action`, `entity_type`, `entity_id`, `before jsonb`, `after jsonb`, `request_id`. Append-only |

### State machines

Implemented as pure functions in `app/domain/`: `next_status(current, event) -> new | error`.
Illegal transitions raise; there is a test for every arrow and for a sample of non-arrows.

```
Order:         pending ─► paid ─► partially_refunded ─► refunded
                  │        └────────────────────────────►┘
                  ├─► failed ─► (pending again on retry of the same order)
                  └─► canceled

Subscription:  incomplete ─► trialing ─► active ◄─► past_due ─► canceled
                    │                       │                     ▲
                    └─► canceled            └─(period end, cancel_at_period_end)─┘

Payment:       processing ─► succeeded | failed | canceled
               requires_action ─► processing
```

### API

All JSON, under `/api/v1`. Errors use one shape: `{"error": {"code": "discount_expired",
"message": "...", "field": "code"}}`. Lists use keyset pagination (`?after=<cursor>&limit=50`),
not OFFSET. Mutating endpoints that create money movement require an `Idempotency-Key` header.

**Public**

| Method | Path | Purpose |
|---|---|---|
| GET | `/catalog/categories` | Categories with product counts |
| GET | `/catalog/products?category=&q=` | Active products with their active prices |
| GET | `/catalog/products/{slug}` | Product detail |
| GET / POST / PATCH / DELETE | `/cart`, `/cart/items`, `/cart/items/{id}` | Guest or user cart. Guest cart merges into the user's on login |
| POST | `/cart/discount` | Apply a code; returns the recalculated cart or a specific error code |
| POST | `/checkout/quote` | Address in → subtotal, discount, tax, total. No side effects |
| POST | `/checkout` | **Idempotent.** Creates a pending order + Stripe PaymentIntent; returns `client_secret` and order number |
| GET | `/checkout/orders/{number}` | Poll after redirect: pending / paid / failed |

**Auth**

`POST /auth/register`, `/auth/login`, `/auth/logout`, `/auth/verify-email`,
`/auth/forgot-password`, `/auth/reset-password`, `GET /auth/me`.

**Account** (logged in)

| Method | Path | Purpose |
|---|---|---|
| GET | `/account/orders`, `/account/orders/{number}` | History; detail includes license keys and download links |
| GET | `/account/subscriptions` | Live and past |
| POST | `/account/subscriptions/{id}/cancel` | Sets `cancel_at_period_end` |
| POST | `/account/subscriptions/{id}/resume` | Clears it, if the period has not ended |
| PUT | `/account/subscriptions/{id}/payment-method` | Switch card |
| GET / POST / DELETE | `/account/payment-methods` | Add via SetupIntent; set default; remove |
| POST | `/account/redeem` | **Idempotent.** Redeem a single-use code |
| PATCH | `/account/profile`, `/account/email`, `/account/password` | Email change sends a verification link to the new address |

**Admin** (role = admin, everything audited)

| Area | Endpoints |
|---|---|
| Dashboard | `GET /admin/metrics?from=&to=`: revenue by day, MRR, active subscriptions, churn, refunds, top products |
| Products | CRUD; `POST /admin/products/{id}/prices` (new price), `POST /admin/prices/{id}/deactivate`; image upload; `POST /admin/products/{id}/license-keys` (bulk load, CSV) |
| Orders | `GET /admin/orders?q=&status=&from=&to=&sort=` with search across order number, customer email and name (pg_trgm); detail; `POST /admin/orders/{id}/refunds` (idempotent, partial allowed) |
| Customers | list + search, detail (orders, subscriptions, sessions), revoke sessions, grant a product manually (creates a `redemption` order at 0) |
| Subscriptions | list with filters; cancel now or at period end; retry payment now |
| Discounts | CRUD, redemption list |
| Redeem codes | generate a batch (N codes for a price, a label), export CSV, list with redeemed status |
| Tax | rates CRUD (the exclusion constraint returns a clean 409 on overlap); lookup cache view |
| Webhooks | event list with filters, payload viewer, `POST /admin/webhook-events/{id}/replay` |
| Jobs | list by status, retry a dead job |
| Audit log | filter by actor, entity, date |

**Webhooks:** `POST /webhooks/stripe`: verify the signature, insert into `webhook_events`
(`ON CONFLICT (provider, event_id) DO NOTHING`), enqueue a `process_webhook` job in the same
transaction, return 200. Processing happens in the worker, never in the request.

### Core flows

**One-time checkout**

1. `POST /checkout` with an `Idempotency-Key`. In one transaction: lock the cart, re-price it
   from current active prices (never trust the client), re-validate the discount, compute tax,
   insert `orders` (pending) + `order_items` snapshots, mark the cart converted.
2. Create the Stripe PaymentIntent with `metadata.order_id` and Stripe's own idempotency key
   derived from the order id. Store the `payments` row. Return `client_secret`.
3. The frontend confirms with the Payment Element and redirects to the confirmation page,
   which polls the order.
4. `payment_intent.succeeded` arrives as a webhook → job → one transaction: mark payment
   succeeded, order paid, record the discount redemption, assign license keys from the pool
   (`FOR UPDATE SKIP LOCKED`), write the audit row, enqueue the receipt email.
5. If the pool is empty: the order is still paid; a `license_key_shortage` row in the jobs
   queue alerts the admin. Never fail a paid order on fulfilment.

**Subscription start:** same as checkout, with `setup_future_usage=off_session` on the
PaymentIntent (or a SetupIntent when there is a trial). The success handler creates the
subscription with `current_period_end = start + interval` (calendar math in `domain/`, with
month-end clamping: Jan 31 + 1 month = Feb 28/29).

**Renewals (the engine)**

- A scheduler job runs every 5 minutes: find subscriptions with `current_period_end <= now()`
  and status active or trialing, and enqueue `renew_subscription` with
  `dedupe_key = 'renew:{subscription_id}:{current_period_end}'`. Running it twice enqueues once.
- The renewal job: lock the subscription row, check it still needs renewing, apply
  `cancel_at_period_end` (→ canceled, no charge), else create a `renewal` order (discount
  periods, current tax), charge off-session with Stripe's idempotency key = the order id.
- Success → extend the period, active. Failure → past_due, schedule retries at +1, +3, +5 days
  (`dunning` emails each time); after the last failure → canceled. A customer updating their
  card while past_due triggers an immediate retry.
- Every transition writes `subscription_events`.

**Refunds:** lock the payment row (`SELECT … FOR UPDATE`), sum existing non-failed refunds,
reject if the new amount exceeds what is left, insert a pending refund, commit; call Stripe
with idempotency key = refund id; the `charge.refunded` webhook (or the API response) marks it
succeeded and moves the order to partially_refunded / refunded. Full refunds revoke license
keys.

**Redeem codes:** one statement claims the code:
`UPDATE redeem_codes SET redeemed_by = …, redeemed_at = now() WHERE code = … AND redeemed_at
IS NULL RETURNING …`. Zero rows → already used. Then create a 0-total `redemption` order and
fulfil it, in the same transaction.

**Discount limits:** the global cap is a conditional update
(`UPDATE discounts SET redemption_count = redemption_count + 1 WHERE id = … AND
redemption_count < max_redemptions`), run when the order is paid. The CHECK constraint is the
backstop.

### Correctness requirements (each has a test)

| # | Requirement | How |
|---|---|---|
| C1 | A webhook delivered twice is processed once | UNIQUE `(provider, event_id)` + handler checks current state |
| C2 | `POST /checkout` retried with the same key returns the same order and never creates two PaymentIntents | `idempotency_keys` + Stripe idempotency key |
| C3 | Two buyers racing for the last license key: one gets it, the other's order is flagged, no key is assigned twice | `FOR UPDATE SKIP LOCKED` + UNIQUE on `order_item_id` |
| C4 | Two admins refunding at once can't refund more than was paid | Row lock on the payment |
| C5 | A discount with 1 redemption left, used by two orders at once, is redeemed once | Conditional UPDATE + CHECK |
| C6 | Two workers can't both renew the same subscription | `dedupe_key` UNIQUE + row lock in the job |
| C7 | A worker that dies mid-job: the job is retried after `locked_until`; the retry does not double-charge | Lease timeout + Stripe idempotency key from the order id |
| C8 | Webhooks arriving out of order (`succeeded` before `processing`) end in the right state | State machine ignores backwards transitions |
| C9 | Prices and names on old orders never change | Snapshots on `order_items` |
| C10 | Overlapping tax rate ranges are rejected | Exclusion constraint |

Concurrency tests (`tests/concurrency/`) use two real connections and a `threading.Barrier`
so both transactions run at the same moment. They can't use the rollback-per-test fixture;
they truncate instead.

### Security

- Passwords: argon2id. Login: same error and similar timing for unknown email and wrong
  password; lockout from `login_attempts`.
- Session tokens and auth tokens: 32 random bytes, only the SHA-256 is stored.
- CSRF: SameSite=Lax cookie plus a required custom header (`X-Requested-With`) on mutations.
- Admin endpoints check the role in a dependency, never in the handler.
- Webhook signatures verified with the raw request body.
- Every SQL value is a bound parameter. `text()` queries included.
- No card data ever touches our server (Payment Element), so we stay in the simplest PCI scope.
- Rate limits on login, register, forgot-password, discount apply and redeem.

### Observability

Request id middleware (incoming `X-Request-Id` or a new one) bound into structlog and stored
on audit rows and jobs. Log every state transition at info. `/healthz` (process up) and
`/readyz` (DB reachable, migrations current). Phase 8 adds OpenTelemetry traces.

---

## Frontend

### Stack

Next.js App Router, TypeScript strict, Tailwind, a small component kit (shadcn/ui).
Server components fetch catalog pages (fast, indexable). Client components with TanStack
Query handle cart, checkout, account and admin. All API calls go through a typed client
generated from `/openapi.json` (`npm run gen:api`); a hand-written fetch to the API is a bug.
Stripe Payment Element via `@stripe/react-stripe-js`. Forms: react-hook-form + zod.

The API sets the session cookie; the Next app proxies `/api/*` to FastAPI (same origin, no
CORS in production).

### Pages

**Storefront**

| Route | Contents |
|---|---|
| `/` | Featured products, categories |
| `/c/[slug]` | Category listing |
| `/p/[slug]` | Product: images, description, price options (one-time vs monthly/yearly), add to cart |
| `/cart` | Items, quantities, discount code field with specific errors, subtotal |
| `/checkout` | Billing address → quote (tax shown live) → Payment Element → pay. Disable the button while submitting; one idempotency key per checkout attempt, kept in sessionStorage |
| `/checkout/complete?order=` | Polls the order: "processing" → receipt with license keys, or failure with retry |
| `/login`, `/register`, `/forgot-password`, `/reset-password/[token]`, `/verify-email/[token]` | Auth |

**Account**

| Route | Contents |
|---|---|
| `/account` | Overview: active subscriptions, recent orders |
| `/account/orders`, `/account/orders/[number]` | History; detail with keys (copy button), downloads, invoice PDF later |
| `/account/subscriptions` | Status, next charge date and amount, cancel / resume, change card. past_due shows a banner with "update card" |
| `/account/payment-methods` | Cards, set default, add (SetupIntent) |
| `/account/redeem` | Redeem a code |
| `/account/settings` | Name, email (with verification notice), password |

**Admin** (`/admin`, role-gated in middleware and again by the API)

| Route | Contents |
|---|---|
| `/admin` | Metrics: revenue chart, MRR, active subs, churn, refunds, top products, date range |
| `/admin/products`, `/admin/products/[id]` | List; editor with prices (add new, deactivate), images, license key pool (count free / assigned, CSV upload) |
| `/admin/orders`, `/admin/orders/[number]` | Search-as-you-type, filters, sort, keyset pagination; detail with payments, refunds, items, keys, timeline from audit log; refund dialog (partial amount) |
| `/admin/customers`, `/admin/customers/[id]` | Search; detail with orders, subscriptions, sessions; grant product |
| `/admin/subscriptions` | Filter by status; cancel, retry payment |
| `/admin/discounts`, `/admin/redeem-codes` | CRUD; batch generate + CSV export |
| `/admin/tax` | Rates table with effective ranges; lookup cache |
| `/admin/webhooks`, `/admin/jobs` | Event and job lists with status, payload viewer, replay / retry buttons |
| `/admin/audit` | Filterable log |

### Frontend quality bar

Loading, empty and error states on every page. Money formatted in one helper. Keyboard
accessible forms. Playwright tests for the three paths that matter: buy a one-time product,
start a subscription, admin refund.

---

## Definition of done for each phase

- Migrations run up and down cleanly in CI.
- New tables have their constraints; new flows have their correctness tests.
- `ruff`, `mypy`, `pytest` and the frontend build pass in CI.
- The deployed demo is updated and still works with Stripe test cards.
- `docs/decisions/` has a short note for any choice that took more than an hour to make
  (what, options, why). These notes are interview material.
