# storefront-api

The backend for Storefront: a store for digital products and subscriptions, built on FastAPI and PostgreSQL. Catalog, accounts, cart, Stripe checkout, license key delivery, refunds, our own subscription renewal engine, discounts and sales tax, with Postgres enforcing every rule it can.

| Repo | |
|---|---|
| **storefront-api** (this one) | FastAPI, SQLAlchemy 2, PostgreSQL, a Postgres-backed job queue |
| [storefront-contracts](https://github.com/sebbers/storefront-contracts) | The OpenAPI schema and the TypeScript types generated from it |
| [storefront-fe](https://github.com/sebbers/storefront-fe) | Next.js storefront and admin console |

- **What it does:** [docs/SPEC.md](docs/SPEC.md): data model, state machines, API, the checkout flow, and the correctness guarantees with the tests that prove them.
- **How it's being built:** [docs/ROADMAP.md](docs/ROADMAP.md): ten shippable phases.

## How it's built

Built with coding agents working from the spec, with me reviewing every change. The spec's correctness requirements (C1–C10) each have a test, and the concurrency tests race real parallel database connections. [docs/ROADMAP.md](docs/ROADMAP.md) still shows the original plan to hand-write the core; that plan was dropped.

**Status:** backend complete: catalog, accounts with GitHub sign-in, cart and Stripe checkout (with trials), license keys, refunds, a subscription renewal engine with dunning, discounts and redeem codes, sales tax, usage-based billing, a double-entry ledger with daily reconciliation, A/B experiments, admin operations, GraphQL, OpenTelemetry and Prometheus. 2,000+ tests, including the spec's correctness requirements C1–C10 with real concurrency tests.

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
