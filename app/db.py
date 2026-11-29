"""Database access: one engine per process, sessions, and the transaction boundary helper.

Services own their transaction boundaries. They receive a Session and call `commit()` exactly
where the spec draws a boundary (for example: commit the pending order, then call Stripe).
In tests the Session is bound to an outer transaction with `join_transaction_mode=
"create_savepoint"`, so those commits only release savepoints and every test rolls back.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, TextClause, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings


@lru_cache
def get_engine() -> Engine:
    # pool_pre_ping: a connection killed by Postgres or a network blip is replaced instead of
    # failing the next request. pool_size + max_overflow caps connections per process.
    settings = get_settings()
    return create_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_pre_ping=True,
    )


@lru_cache
def get_sessionmaker() -> sessionmaker[Session]:
    # expire_on_commit=False: objects stay readable after a commit (we return them as API
    # responses after committing), at the cost of possibly stale attributes.
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def new_session() -> Session:
    return get_sessionmaker()()


@contextmanager
def transaction(session: Session | None = None) -> Iterator[Session]:
    """Run the block as one Postgres transaction: commit on success, roll back and re-raise on
    error. With no session given, opens one and returns its connection to the pool after."""
    owned = session is None
    s = session or new_session()
    try:
        yield s
        s.commit()
    except BaseException:
        s.rollback()
        raise
    finally:
        if owned:
            s.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request. Anything not committed is rolled back."""
    s = new_session()
    try:
        yield s
    finally:
        s.close()


def ping(session: Session) -> bool:
    return bool(session.execute(text("SELECT 1")).scalar_one() == 1)


def execute_count(session: Session, statement: TextClause, params: Mapping[str, Any] | None = None) -> int:
    """Run an UPDATE/DELETE and return how many rows it touched."""
    result = cast(CursorResult[Any], session.execute(statement, params or {}))
    return int(result.rowcount)
