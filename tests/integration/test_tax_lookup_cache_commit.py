"""The service answer's cache entry is committed on its own, so a caller that rolls back (the
guest checkout quote never commits) still leaves the answer cached for the next lookup."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from app.db import new_session
from app.services import tax_lookup
from app.services.tax_lookup import ServiceAnswer, hash_for, lookup
from tests.factories.tax import SF, StubService

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_configured_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tax_lookup, "default_service", lambda: None)


def test_cache_entry_survives_the_callers_rollback(committed_db: None) -> None:
    svc = StubService(answer=ServiceAnswer("SF via service", 870))
    caller = new_session()
    try:
        loc = lookup(caller, SF, on=NOW.date(), now=NOW, service=svc)
        assert loc is not None and loc.source == "service"
        caller.rollback()  # what the quote route's request session does
    finally:
        caller.close()

    with new_session() as s:
        row = s.execute(
            text("SELECT jurisdiction, rate_bps, source FROM tax_lookups WHERE address_hash = :h"), {"h": hash_for(SF)}
        ).one()
        assert tuple(row) == ("SF via service", 870, "service")
        again = lookup(s, SF, on=NOW.date(), now=NOW, service=svc)
        assert again is not None and again.cached
    assert len(svc.calls) == 1
