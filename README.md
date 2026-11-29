# storefront-api

The backend for Storefront: a store for digital products and subscriptions, built on FastAPI and PostgreSQL. Catalog, accounts, cart, Stripe checkout, license key delivery, refunds, our own subscription renewal engine, discounts and sales tax, with Postgres enforcing every rule it can.

| Repo | |
|---|---|
| **storefront-api** (this one) | FastAPI, SQLAlchemy 2, PostgreSQL, a Postgres-backed job queue |
| [storefront-contracts](https://github.com/sebbers/storefront-contracts) | The OpenAPI schema and the TypeScript types generated from it |
| [storefront-fe](https://github.com/sebbers/storefront-fe) | Next.js storefront and admin console |

- **What it does:** [docs/SPEC.md](docs/SPEC.md): data model, state machines, API, the checkout flow, and the correctness guarantees with the tests that prove them.
- **How it's being built:** [docs/ROADMAP.md](docs/ROADMAP.md): ten shippable phases.

## How it's built: by hand where it matters

I'm using this project to get sharp again on Python and PostgreSQL, so the roadmap labels every task **HAND**, **PAIR** or **AGENT**. Schema and migrations, money math, state machines, anything with a lock, a transaction boundary or an idempotency key, the job queue and the report SQL are written by hand. Coding agents write tooling, CI, seed scripts and the frontend, and review the hand-written code. [CLAUDE.md](CLAUDE.md) tells agents which paths they must not write. [notes/lessons.md](notes/lessons.md) records what I got wrong.

**Status:** Phase 0 (skeleton). Tooling, CI, config, logging and request IDs are in place; the database layer is next.

## Run it locally

Needs Python 3.13 with [uv](https://docs.astral.sh/uv/) and PostgreSQL 19 on port 5433 with databases `storefront_dev` and `storefront_test`.

```sh
cp .env.example .env
make setup
make migrate
make api        # http://localhost:8000/healthz, schema at /api/v1/openapi.json
make check      # lint, types, tests
```

### Changing the API contract

After changing a route or a request/response model, publish the new schema to the contracts repo (cloned next to this one):

```sh
make contract          # writes ../storefront-contracts/openapi.json and regenerates its types
make contract-check    # what CI runs: the API's schema must match the published contract
```

## License

MIT
