"""Read-only GraphQL API at /graphql (strawberry). See docs/decisions/0007-graphql.md.

REST under /api/v1 stays the main API. GraphQL is for read-heavy clients that want one round
trip for a screen (the mobile app, partner integrations): catalog, one product, and the
signed-in customer's orders and subscriptions. No mutations.
"""
