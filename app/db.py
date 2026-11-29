"""Database access. HAND: you write this file (see docs/ROADMAP.md, Phase 0).

What it needs to provide:

1. `engine`: one SQLAlchemy Engine for the process, built from `get_settings().database_url`.
   Decide `pool_size`, `max_overflow` and `pool_pre_ping`, and be able to say why.

2. `SessionLocal`: a `sessionmaker` bound to the engine. Look up `expire_on_commit` and decide
   what you want; write one sentence about it in notes/.

3. `transaction()`: a context manager used by every service:

       with transaction() as session:
           ...  # all reads and writes here are one Postgres transaction

   - commits if the block finishes
   - rolls back if the block raises, and re-raises the exception
   - always returns the connection to the pool

4. `get_session()`: a FastAPI dependency that yields a session for read-only routes.

Then add `GET /readyz` in app/main.py: run `SELECT 1` and report whether migrations are at
head. Return 503 if not.

Questions to answer in notes/ when you're done:
- What happens to an open transaction if the code inside `with` raises?
- Two requests run at once. Do they share a session? A connection? Why does that matter?
- What does psycopg do with a connection whose transaction was never committed?
"""
