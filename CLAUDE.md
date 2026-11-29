# Storefront

Read `docs/SPEC.md` (what to build) and `docs/ROADMAP.md` (phases).

This is the backend. The frontend is `storefront-fe` and the API contract (OpenAPI schema +
generated TypeScript types) is `storefront-contracts`; after changing a route or model, run
`make contract` and commit the result in that repo. The docs describe the original single-repo
layout: `backend/` there means the root of this repo.

Agents may write any code here, including schema, money math, state machines, checkout, the
job queue and auth. Hold that code to the spec's correctness requirements (C1–C10): every one
has a test, and concurrency tests use real parallel connections.

## Never

- Read or copy from other projects on this machine (for example `~/dev/account-manager`).
  Everything here is written from scratch.
- Use floats for money.
- Put SQL in route handlers.
