# Storefront: Roadmap

> **Update (Nov 29, 2026):** the HAND / PAIR / AGENT split below was the original plan for using
> this project to relearn Python and SQL. It was dropped: the whole codebase, including the parts
> labelled HAND, is now agent-written and reviewed by me. The labels are kept as a record of the plan.

Ten phases, each one shippable. Sizes assume about 10 hours a week; scale them to what you
actually have. The repo goes public at the end of Phase 3, when there is a live demo where
someone can buy something with a test card.

## Who writes what

The project has two goals that pull against each other: **ship a convincing product** and
**actually relearn Python and SQL**. Agents are great at the first and erase the second. So
the split is by what an interviewer will ask you to explain or write live.

| Label | Meaning |
|---|---|
| **HAND** | You write it, no agent output pasted in. You may ask an agent *questions* ("what does SKIP LOCKED do when…"), never for the code. When done, an agent reviews it |
| **PAIR** | You write the first version or the tests; an agent reviews, adds edge cases, or extends a pattern you already wrote by hand once |
| **AGENT** | An agent writes it from the spec; you read every diff before it's committed and must be able to explain it |

**Always HAND:** schema and migrations · money math · state machines · anything with a lock,
a transaction boundary or an idempotency key · the job queue · the SQL for reports and search
· the first test of each kind.

**Always AGENT:** project config and tooling · Dockerfiles, CI, deploy config · the frontend
(you already know React; it is not what you're studying) · seed scripts · emails · repetitive
CRUD after you've written the first one · README polish.

**Agents are always welcome as:** reviewer of your HAND code ("review this like a senior
engineer at a payments company"), explainer, test-case brainstormer, and the person who
writes the frontend against your API.

The repo's `CLAUDE.md` tells agents which paths are HAND, so they stop and tell you instead
of writing them.

---

## Phase 0: Skeleton (1 week)

Nothing domain-specific. The goal is that `make dev` starts everything and CI is green.

| Task | Who |
|---|---|
| `uv` project, `ruff`, `mypy`, `pytest` config, `Makefile` | AGENT |
| `docker-compose.yml`: Postgres 17, Mailpit; API and worker containers | AGENT |
| FastAPI app with `/healthz`, settings via pydantic-settings, structlog + request id middleware | AGENT, then you read every line and annotate anything new in `notes/` |
| `db.py`: engine, session factory, a `transaction()` context manager | **HAND**. Small, but it's the base of every correctness guarantee later |
| Alembic setup; migration `0001` that enables `citext`, `pg_trgm`, `btree_gist` | AGENT setup, **HAND** migration |
| Test fixtures: a test database, a rollback-per-test session, a `TestClient` | PAIR: you write the rollback fixture, the agent wires the rest |
| GitHub Actions: lint, types, migrate up/down, tests | AGENT |
| Next.js app, Tailwind, shadcn, the `/api` proxy, `gen:api` script | AGENT |

**Learn:** Python packaging and virtualenvs, context managers (`with`), how a DB connection
pool and a transaction actually relate. NeetCode warm-ups continue in a separate folder.

---

## Phase 1: Catalog and admin products (1.5 weeks)

| Task | Who |
|---|---|
| Migration: `categories`, `products`, `product_images`, `prices`, `users` (just enough for admin) | **HAND** |
| `domain/money.py`: a `Money` type (cents + currency), add/subtract, percent of with explicit rounding (banker's or half-up: decide and write a decision note) | **HAND**, tests first |
| Repositories for products and prices | **HAND** the first one (products); PAIR the rest |
| Public catalog endpoints with Pydantic response models | **HAND** the first route; AGENT the others following it |
| Admin product CRUD + "new price / deactivate price" | PAIR |
| Seed script with ~20 demo products | AGENT |
| Storefront pages `/`, `/c/[slug]`, `/p/[slug]`; admin product list and editor | AGENT |

**Learn:** dataclasses vs Pydantic models, type hints, `Decimal` vs `int` cents and why we pick
int, foreign keys and `ON DELETE` choices, why prices are immutable.

**Interview story:** "Prices are append-only, so history can't be rewritten."

---

## Phase 2: Accounts and auth (1.5 weeks)

| Task | Who |
|---|---|
| Migration: `sessions`, `auth_tokens`, `login_attempts`; finish `users` | **HAND** |
| Password hashing, session create / validate / revoke, token hashing | **HAND** |
| `current_user` and `require_admin` dependencies | **HAND** |
| Register, login (with lockout), logout, verify email, forgot / reset password, email change | PAIR: you write login and the lockout query; the agent writes the rest in the same style |
| Email sending through Mailpit (sent synchronously for now; moves to the job queue in Phase 3) | AGENT |
| Auth pages, account settings page, Next middleware for gated routes | AGENT |
| Tests: lockout after 5 failures, expired token, reused reset token | **HAND** |

**Learn:** FastAPI dependency injection, `secrets` module, timing-safe comparison, why we store
hashes of tokens, cookie flags.

---

## Phase 3: Cart, checkout, orders, webhooks, deploy (3 weeks) → repo goes public

The most important phase. Do it slowly.

| Task | Who |
|---|---|
| Migration: `carts`, `cart_items`, `orders`, `order_items`, `payments`, `license_keys`, `idempotency_keys`, `webhook_events`, `jobs`, `audit_log` | **HAND** |
| Cart endpoints + guest-to-user merge on login | PAIR |
| `domain/pricing.py`: cart → line totals → order totals (no discount or tax yet, but leave the slots) | **HAND**, tests first |
| `domain/order_state.py` + `payment_state.py` state machines | **HAND**, tests first |
| `PaymentProvider` protocol, `FakeProvider` for tests, `StripeProvider` | **HAND** the protocol and fake; PAIR the Stripe implementation (SDK details are fine to look up) |
| Idempotency-key middleware or dependency | **HAND** |
| `services/checkout.py` (flow in SPEC) | **HAND** |
| Job queue: enqueue, claim with `SKIP LOCKED`, complete, fail with backoff, dead after max attempts, lease timeout | **HAND** |
| Worker process loop, graceful shutdown on SIGTERM | PAIR |
| Webhook endpoint + `process_webhook` handler for `payment_intent.*` | **HAND** |
| Fulfilment: license key assignment, receipt email via the job queue | **HAND** the key assignment; AGENT the email template |
| Correctness tests C1, C2, C3, C7, C8, C9 | **HAND** C1–C3; PAIR the rest |
| Cart, checkout with Payment Element, completion page, account order pages | AGENT |
| Deploy to Fly: API, worker, web, managed Postgres, Stripe test keys, webhook endpoint | AGENT, you run each command yourself |
| README: what it is, live demo link, architecture diagram, "correctness guarantees" table linking to the tests | AGENT draft, you rewrite the intro in your own words |

**Read:** DDIA chapter 7 (transactions) before the checkout service, chapter 11 (streams,
the outbox idea) before the job queue.

**Learn:** isolation levels (Read Committed is the default; what it does and doesn't
protect), `SELECT … FOR UPDATE`, `SKIP LOCKED`, `ON CONFLICT`, the transactional outbox,
at-least-once delivery.

**Interview stories:** idempotent checkout; webhook dedupe; "never fail a paid order on
fulfilment"; why the job queue lives in Postgres.

---

## Phase 4: Refunds, admin orders, audit (1.5 weeks)

| Task | Who |
|---|---|
| Migration: `refunds`; trigram indexes for order search | **HAND** |
| `services/refunds.py` with the row lock; full refund revokes keys | **HAND** |
| Correctness test C4 | **HAND** |
| Admin order search query (number, email, name; filters; sort; keyset pagination) | **HAND** the SQL. Run `EXPLAIN ANALYZE` before and after the indexes and paste both into a decision note |
| Audit log writes for every admin action | PAIR |
| Admin orders list, detail with timeline, refund dialog; customers pages | AGENT |

**Learn:** keyset vs OFFSET pagination, GIN and trigram indexes, reading a query plan.

---

## Phase 5: Subscriptions and the renewal engine (3 weeks)

| Task | Who |
|---|---|
| Migration: `subscriptions`, `subscription_events`, `payment_methods` | **HAND** |
| `domain/billing_periods.py`: period math with month-end clamping, trials | **HAND**, tests first (Jan 31, leap years, yearly on Feb 29) |
| `domain/subscription_state.py` | **HAND** |
| Subscription start in checkout (`setup_future_usage`), SetupIntent for trials and adding cards | PAIR |
| Scheduler + `renew_subscription` job + dunning retries | **HAND** |
| Cancel at period end, resume, change card (triggers retry when past_due) | PAIR |
| Correctness test C6 | **HAND** |
| Dunning and renewal emails | AGENT |
| Account subscriptions and payment-methods pages, admin subscriptions page | AGENT |
| Test clock: a `Clock` dependency so tests can jump time forward without sleeping | **HAND** |

**Read:** DDIA chapter 8 (clocks, timeouts, process pauses) before the renewal job.

**Learn:** time zones and `timestamptz`, why "now" must be injectable, partial unique
indexes, designing retries that can't double-charge.

**Interview story:** "We owned the renewal engine instead of Stripe Billing. Here's how a
renewal survives a worker crash."

---

## Phase 6: Discounts and redeem codes (1.5 weeks)

| Task | Who |
|---|---|
| Migration: `discounts`, `discount_products`, `discount_redemptions`, `redeem_codes` | **HAND** |
| `domain/discounts.py`: eligibility (dates, minimum, product scope, per-customer limit) and allocation across lines (percent, fixed amount spread with leftover cents) | **HAND**, tests first. The leftover-cent allocation is a good live-coding question |
| Redemption cap (conditional UPDATE), redeem-code claim | **HAND** |
| Correctness test C5 | **HAND** |
| Subscription discounts with `duration` (once / repeating / forever) applied in renewals | PAIR |
| Admin discounts and redeem-code batch pages, CSV export; cart discount UI | AGENT |

---

## Phase 7: Tax (1.5 weeks)

| Task | Who |
|---|---|
| Migration: `tax_rates` with the exclusion constraint, `tax_lookups` | **HAND** |
| `domain/tax.py`: rate × taxable amount per line, rounding per line vs per order (decide, note it) | **HAND** |
| Address → jurisdiction lookup client with cache and fallback (new, written fresh against a public rate service) | PAIR |
| Tax in quote, checkout, renewals; tax report query (by jurisdiction, by month) | **HAND** the report SQL |
| Correctness test C10 | **HAND** |
| Tax UI in checkout, admin tax pages | AGENT |

---

## Phase 8: Metrics and performance (2 weeks)

| Task | Who |
|---|---|
| Metrics SQL: revenue by day (`generate_series` to fill gaps), MRR, active subscriptions over time, churn rate, top products | **HAND**. Window functions and CTEs; this is the most-asked SQL in interviews |
| `scripts/load_test_data.py`: 1M orders, 100k customers | AGENT |
| Re-run every list and report query at that size; fix with indexes or rewrites; write up before/after plans | **HAND** |
| Convert one router to `async def` + async session; note what changed | **HAND** |
| OpenTelemetry traces for API and worker | AGENT |
| Admin dashboard charts | AGENT |

**Read:** DDIA chapter 3 (storage and indexes), then chapter 2 (data models) as a look back
at the Mongo-vs-relational choices you made.

---

## Phase 9: PayPal (2 weeks, optional)

A second provider behind the same `PaymentProvider` protocol. The test is whether Phases 3–5
abstracted the right things. Webhooks, capture, refunds, and vaulted payment methods for
renewals.

| Task | Who |
|---|---|
| Provider implementation | PAIR |
| Changes to the protocol it forces | **HAND**, with a decision note on what the first abstraction got wrong |
| UI | AGENT |

**Read:** DDIA chapter 5 (replication) whenever; it's background for the follow-up
questions you'll get on this design.

---

## Review loop

After each HAND task, before committing, ask an agent:

> Review `<files>` as a senior engineer at a payments company. Look for race conditions,
> missing constraints, transaction boundaries in the wrong place, and non-idempotent retries.
> Don't rewrite it; list the problems and let me fix them.

Fix the problems yourself. Keep a running `notes/lessons.md`: one line per thing you got
wrong. That file is your interview prep.
