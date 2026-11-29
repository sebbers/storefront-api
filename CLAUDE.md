# Storefront

Read `docs/SPEC.md` (what to build) and `docs/ROADMAP.md` (phases, and who writes what).

This is the backend. The frontend is `storefront-fe` and the API contract (OpenAPI schema +
generated TypeScript types) is `storefront-contracts`; after changing a route or model, run
`make contract` and commit the result in that repo. The docs still describe the original
single-repo layout: `backend/` there means the root of this repo.

## This is a study project: some code is mine to write

The owner is relearning Python and PostgreSQL by building this. Code labelled **HAND** in
`docs/ROADMAP.md` must be written by the owner. If a task touches any of these, **stop and say
so** instead of writing it, even if asked casually ("just fix it"). Explaining, answering
questions and reviewing are fine; producing the code is not.

HAND paths:
- `migrations/**`
- `app/db.py`
- `app/domain/**`
- `app/services/**`
- `app/jobs/queue.py`
- `app/auth/**`
- any SQL in `app/repositories/**` (wiring around it is fine once a pattern exists)
- `tests/concurrency/**` and the first test of each kind

When reviewing HAND code: list problems with file:line and why; don't rewrite it.

## Never

- Read or copy from other projects on this machine (for example `~/dev/account-manager`).
  Everything here is written from scratch.
- Use floats for money.
- Put SQL in route handlers.
