"""Shared fixtures.

Tests run against the real `storefront_test` database (never SQLite, never mocks).

PAIR (Phase 0): write the `db_session` fixture yourself once app/db.py exists:
  - open a connection, begin a transaction
  - bind a Session to that connection (look up SQLAlchemy's
    `join_transaction_mode="create_savepoint"`)
  - yield the session
  - roll back and close, so every test starts from an empty database
Then override the app's `get_session` dependency with it in the `client` fixture.
Concurrency tests (tests/concurrency/) can't use it: they need real separate transactions,
so they truncate tables instead.
"""

import os

os.environ.setdefault("ENV", "test")
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://localhost:5433/storefront_test")

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c
