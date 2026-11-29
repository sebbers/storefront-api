# 0007: GraphQL is a read-only side door; REST stays the main API

Status: accepted (stage 2, platform track)

## Context

The storefront frontend (Next.js) is generated from the OpenAPI schema of the REST API under
`/api/v1`: `openapi-typescript` types, `openapi-fetch` calls, one operation id per route.
Every write that moves money (checkout, refunds, redeem) goes through REST with an
`Idempotency-Key`, a precise error shape (`{"error": {"code", "message", "field"}}`) and an
HTTP status the client branches on.

Two consumers want something else:

- **A mobile app.** One screen is "my account": profile, the last orders with their line
  items, live subscriptions. Over REST that is `/auth/me` + `/account/orders` +
  `/account/orders/{number}` per order + `/account/subscriptions`: 3 + N round trips on a
  phone network. The app wants one request shaped like the screen.
- **Partners** (resellers who sell redeem codes, affiliate sites) want to read the catalog:
  products, prices, images, categories, in whatever shape their site needs, without us
  adding a REST variant per partner.

Both are reads.

## Decision

Mount a **read-only** GraphQL endpoint at `/graphql` (strawberry), next to REST, built on the
same repositories and services:

```graphql
type Query {
  categories: [Category!]!
  products(category: String, search: String, first: Int = 20, after: String): ProductConnection!
  product(slug: String!): Product
  me: Me                      # null when signed out
}
type Me {
  email: String!  name: String!
  orders(first: Int = 20, after: String): OrderConnection!   # items { ... } per order
  subscriptions: [Subscription!]!
}
```

REST remains the API of record:

| | REST `/api/v1` | GraphQL `/graphql` |
|---|---|---|
| Writes (cart, checkout, refunds, admin) | yes | **never** (no Mutation type) |
| Idempotency keys, rate limits, CSRF header | yes | not needed: read-only |
| Admin | yes | no |
| Contract for the web frontend | OpenAPI → generated TS | not used |
| Caching | HTTP caching per URL | per-request DataLoader cache only |
| Errors | HTTP status + `error.code` | HTTP 200 + `errors[].extensions.code` (same codes) |

Why not GraphQL for everything:

- **Money paths need HTTP semantics.** Idempotent POSTs with replay headers, 409 on a request
  in progress, 502 "safe to retry": these map onto HTTP status codes and headers. GraphQL
  returns 200 for everything and would need a second, ad-hoc protocol for retries.
- **One contract for the main client.** The generated OpenAPI types are already the frontend's
  source of truth. Two contracts for the same screens means two places to keep in sync.
- **Cost control.** A REST route has a fixed cost we can measure and index for. An arbitrary
  GraphQL document doesn't, so the GraphQL surface is kept small and bounded (below).
- **Authorization stays simple.** No admin data in the graph, and `me` is the only way into
  customer data, so there is no per-field ACL to get wrong.

## How it is built

- **Same code paths.** Resolvers call `services.catalog` (categories, query normalization),
  `repositories.catalog.search_products` (the same ranked, keyset query as
  `GET /catalog/products`), and `services.checkout.list_orders`. Cursors are the same, so a
  `next_cursor` from REST works as `after` in GraphQL and vice versa.
- **No N+1.** Per-request DataLoaders batch `Product.prices`, `Product.images` and
  `Order.items`: a page of 50 products with prices and images is 4 queries (category check,
  page, prices, images), and 50 orders with items is 2 plus the session lookup. Fields not
  asked for are never loaded. Tests count statements (`tests/integration/test_graphql_dataloaders.py`).
- **Sync, like the rest of the app.** strawberry's FastAPI router executes on the event loop,
  where our sync SQLAlchemy session would block every other request. The endpoint is a sync
  FastAPI route (threadpool); inside it the async executor runs on a private event loop, so
  DataLoaders still batch and the session never crosses threads.
- **Auth** is the same session cookie as REST, resolved lazily: a catalog-only query never
  touches `sessions`.
- **Bounds:** `first` is 1..50 on every paged field (`invalid_page_size` otherwise), a depth
  limit (8; the schema has no cycles, the limit keeps it that way), at most 15 aliases (so
  `a: products(first: 50) b: products(first: 50) ...` can't multiply a page), at most 2000
  tokens, and the query string at most 20,000 characters.
- **CSRF:** read-only, and only `Content-Type: application/json` is accepted, which a
  cross-site form can't send and a cross-site `fetch` can't send without a CORS preflight we
  never approve.
- **Errors:** an `AppError` keeps its code (`category_not_found`, `invalid_cursor`) in
  `extensions.code`; parse/validation errors are `invalid_query`; anything else is logged and
  masked as `internal_error`.
- **GraphiQL** is served on `GET /graphql` outside production only. Introspection stays on:
  partners need the schema, and nothing in it is secret.
- Ids are `ID` strings (database ids are `bigint`; GraphQL `Int` is 32-bit). Money is
  `*Cents: Int` plus `currency`, as in REST.

## Consequences

- Adding a field to GraphQL is cheap when a repository already returns it; adding a *write*
  is a decision to revisit here first, not a code change.
- Two batched reads that belong in `repositories/orders.py` and `repositories/subscriptions.py`
  (`items_for_orders`, `subscriptions_for_user`) live in `app/graphql/repository.py` for now
  because those modules belong to other tracks; they move when the owners take them.
- Persisted queries (an allow-list of query hashes for the mobile app) would let us drop the
  general limits for that client; not needed at this size.
