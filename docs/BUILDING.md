# Building Storefront: conventions for every contributor (human or agent)

Read this, `docs/SPEC.md` (what to build) and the code in `app/` before writing anything.

## Layering

```
api/          HTTP only: parse input, call one service, shape the response. No SQL, no money math.
services/     Use cases. Own the transaction boundaries: call session.commit() where the spec draws
              one (e.g. commit the pending order, THEN call Stripe). Call repositories, domain,
              payments, events, audit, jobs.
repositories/ SQL only, one module per aggregate. `text()` with bound parameters, never f-strings
              with values. Return dataclasses or plain dicts/Rows.
domain/       Pure functions and dataclasses. No database, no HTTP, no clock (take `now` as an
              argument). mypy --strict applies here.
handlers/     Job handlers (@handler / @periodic) and event subscribers (@on). One module per area.
```

## Foundation pieces you build on (don't rewrite them)

| Module | Use it for |
|---|---|
| `app/db.py` | `get_session`, `transaction()`, `execute_count()` (rowcount for UPDATE/DELETE) |
| `app/deps.py` | `DB` dependency |
| `app/auth/deps.py` | `User`, `OptionalUser`, `Admin` dependencies; `actor_id(user)` for audit rows |
| `app/auth/sessions.py`, `passwords.py`, `tokens.py` | sessions, argon2id, token hashing |
| `app/clock.py` | `ClockDep`; `FrozenClock` in tests. Never call `datetime.now()` in app code |
| `app/errors.py` | `AppError(code, message, field=, status=)`, `NotFound`, `Conflict`, ... One error shape |
| `app/audit.py` | `record(...)`: every admin action and every money movement, same transaction |
| `app/events.py` | `emit` / `@on`: the documented domain events. Subscribers do DB work only |
| `app/jobs/queue.py` + `registry.py` | `enqueue(..., dedupe_key=)`; handlers must be idempotent |
| `app/emails` | `enqueue_email(...)`; templates in `app/emails/templates/<name>.py` (`render(ctx)`) |
| `app/payments` | `ProviderDep`, `PaymentProvider` protocol, `FakeProvider` (tests and dev) |
| `app/pagination.py` | keyset cursors: `encode_cursor`, `decode_cursor`, `clamp_limit` |
| `app/ratelimit.py` | `rate_limit(name, limit, window_seconds)` route dependency |
| `app/schemas/common.py` | `Page[T]`, `Address`, `ErrorResponse` |
| `app/domain/money.py`, `lines.py` | `Money`, `PricedLine`, `DiscountResult`, `TaxResult` |
| `app/services/discounts.py`, `tax.py` | extension points checkout calls; signatures are a contract |
| `app/config.py` | every setting already exists; don't add to it without asking |

The schema is complete (`migrations/0001`–`0008`). Don't add migrations; if you believe the schema
is wrong, stop and report it.

## Routes, discovery and naming

- A module anywhere under `app/api/` that defines `router = APIRouter(...)` is mounted under
  `/api/v1` automatically. Create files; never edit `app/api/__init__.py` or `app/main.py`.
- Modules under `app/handlers/` are imported at startup (job handlers, periodic jobs, subscribers).
- Request/response models in `app/schemas/<area>.py`. Every route declares `response_model` (or a
  return annotation) so the OpenAPI contract is precise; give routes stable `operation_id`s
  (`"listProducts"`, `"createCheckout"`) and a `tags=[...]`.
- Money in every API shape: `*_cents: int` plus `currency: str`. Never floats.
- Mutations that move money take an `Idempotency-Key` header.
- Admin routes: `Admin` dependency, and `audit.record(...)` for every change.

## Tests

- `tests/unit/` (domain, no DB), `tests/integration/` (repositories + services, `db` fixture),
  `tests/api/` (`client` fixture), `tests/concurrency/` (`committed_db` fixture, real parallel
  connections via `app.db.new_session()` and a `threading.Barrier`).
- Factories: `tests/factories/__init__.py` (users, login, products). Add your own in
  `tests/factories/<area>.py`.
- Every correctness requirement in SPEC (C1–C10) that your area owns has a test named for it,
  e.g. `test_c2_checkout_retry_returns_same_order`.
- Run with your own database so parallel work doesn't collide:
  `createdb -p 5433 storefront_test_<you>` then
  `DATABASE_URL=postgresql+psycopg://localhost:5433/storefront_test_<you> uv run pytest`.

## Done means

`uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest` all pass.
