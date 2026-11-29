"""Daily reconciliation: does the ledger agree with the payments and refunds tables?

For one UTC day it checks:

(a) cash, per provider: the net debit to cash:<provider> from transactions that occurred that
    day equals the provider's succeeded payments minus succeeded refunds that day;
(b) one-to-one postings: every payment and refund that succeeded that day has a ledger
    transaction (UNIQUE (source_type, source_id) makes "at most one" a schema guarantee, so
    the check is for zero), that transaction moved exactly the source's amount through the
    right cash account and occurred the same day; and every payment/refund transaction that
    occurred that day points at a source that exists and succeeded that day.

A "succeeded on day D" source is one whose status is succeeded and whose last status change
(`updated_at`) falls in D; posting copies that time into `occurred_at`, so a correct ledger
lines up day by day. Sources and postings are read in a single statement, so both come
from the same snapshot even under READ COMMITTED. The result is upserted into
reconciliation_runs (one row per date, so a rerun replaces it). A mismatch is audited and
emailed to every admin.

`compare` is the pure part and is unit tested on its own.
"""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import cast

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.emails import enqueue_email
from app.errors import AppError
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.repositories import ledger as repo
from app.repositories.ledger import CashSource, Posting
from app.schemas.common import Page
from app.schemas.ledger import (
    Mismatch,
    MismatchKind,
    ProviderCash,
    ReconciliationCounts,
    ReconciliationRunOut,
    ReconciliationStatus,
    ReconciliationSummary,
)

log = structlog.get_logger()

SOURCE_TYPES = ("payment", "refund")
MAX_MISMATCHES_IN_EMAIL = 20


def day_window(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(0), tzinfo=UTC)
    return start, start + timedelta(days=1)


@dataclass(frozen=True)
class Comparison:
    providers: list[ProviderCash]
    mismatches: list[Mismatch]

    @property
    def status(self) -> ReconciliationStatus:
        return "mismatched" if self.mismatches else "balanced"


def compare(*, sources: list[CashSource], postings: list[Posting], start: datetime, end: datetime) -> Comparison:
    """Compare a day's succeeded payments/refunds with the ledger. `postings` holds the
    transactions that occurred in [start, end) plus those of `sources` from any day."""

    def in_day(at: datetime | None) -> bool:
        return at is not None and start <= at < end

    mismatches: list[Mismatch] = []
    by_source = {(p.source_type, p.source_id): p for p in postings}
    source_keys = {(s.source_type, s.source_id) for s in sources}

    for s in sources:
        posting = by_source.get((s.source_type, s.source_id))
        if posting is None:
            mismatches.append(
                Mismatch(
                    kind="missing_posting",
                    message=f"succeeded {s.source_type} {s.source_id} has no ledger transaction",
                    provider=s.provider,
                    source_type=s.source_type,
                    source_id=s.source_id,
                    expected_cents=s.cash_cents,
                    actual_cents=0,
                )
            )
            continue
        moved = {k: v for k, v in posting.cash_cents.items() if v != 0}
        if moved != {s.provider: s.cash_cents}:
            mismatches.append(
                Mismatch(
                    kind="amount_mismatch",
                    message=(
                        f"{s.source_type} {s.source_id} moved {s.cash_cents} cents through cash:{s.provider}"
                        f" but transaction {posting.transaction_id} moved {moved or 0}"
                    ),
                    provider=s.provider,
                    source_type=s.source_type,
                    source_id=s.source_id,
                    transaction_id=posting.transaction_id,
                    expected_cents=s.cash_cents,
                    actual_cents=sum(moved.values()),
                )
            )
        elif not in_day(posting.occurred_at):
            mismatches.append(
                Mismatch(
                    kind="timing_mismatch",
                    message=(
                        f"{s.source_type} {s.source_id} succeeded at {s.at.isoformat()} but transaction"
                        f" {posting.transaction_id} occurred at {posting.occurred_at.isoformat()}"
                    ),
                    provider=s.provider,
                    source_type=s.source_type,
                    source_id=s.source_id,
                    transaction_id=posting.transaction_id,
                )
            )

    for p in postings:
        key = (p.source_type, p.source_id)
        if not in_day(p.occurred_at) or p.source_type not in SOURCE_TYPES or key in source_keys:
            continue
        kind: MismatchKind
        if p.source_status is None:
            kind, why = "orphan_posting", "does not exist"
        elif p.source_status != "succeeded":
            kind, why = "orphan_posting", f"is {p.source_status}"
        else:
            at = p.source_at.isoformat() if p.source_at else "?"
            kind, why = "timing_mismatch", f"succeeded on another day ({at})"
        mismatches.append(
            Mismatch(
                kind=kind,
                message=f"transaction {p.transaction_id} posts {p.source_type} {p.source_id}, which {why}",
                source_type=p.source_type,
                source_id=p.source_id,
                transaction_id=p.transaction_id,
                actual_cents=sum(p.cash_cents.values()),
            )
        )

    paid: dict[str, int] = defaultdict(int)
    refunded: dict[str, int] = defaultdict(int)
    for s in sources:
        if s.cash_cents >= 0:
            paid[s.provider] += s.cash_cents
        else:
            refunded[s.provider] -= s.cash_cents
    ledger_cash: dict[str, int] = defaultdict(int)
    for p in postings:
        if in_day(p.occurred_at):
            for provider, cents in p.cash_cents.items():
                ledger_cash[provider] += cents

    providers: list[ProviderCash] = []
    for provider in sorted(set(paid) | set(refunded) | set(ledger_cash)):
        expected = paid[provider] - refunded[provider]
        actual = ledger_cash[provider]
        providers.append(
            ProviderCash(
                provider=provider,
                payments_cents=paid[provider],
                refunds_cents=refunded[provider],
                expected_cents=expected,
                ledger_cents=actual,
                difference_cents=actual - expected,
            )
        )
        if actual != expected:
            mismatches.append(
                Mismatch(
                    kind="cash_mismatch",
                    message=(
                        f"cash:{provider} moved {actual} cents in the ledger;"
                        f" payments minus refunds is {expected} cents"
                    ),
                    provider=provider,
                    expected_cents=expected,
                    actual_cents=actual,
                )
            )
    return Comparison(providers, mismatches)


def _out(run: repo.Run) -> ReconciliationRunOut:
    return ReconciliationRunOut(
        id=run.id,
        run_date=run.run_date,
        status=cast(ReconciliationStatus, run.status),
        summary=ReconciliationSummary.model_validate(run.summary),
        created_at=run.created_at,
    )


def reconcile(session: Session, day: date, *, now: datetime) -> ReconciliationRunOut:
    """Reconcile one UTC day in the caller's transaction and store the run."""
    start, end = day_window(day)
    # One statement, one snapshot: a webhook committing mid-read can't look like a mismatch.
    sources, postings = repo.reconciliation_snapshot(session, start=start, end=end)
    result = compare(sources=sources, postings=postings, start=start, end=end)
    summary = ReconciliationSummary(
        date=day,
        window_start=start,
        window_end=end,
        ran_at=now,
        providers=result.providers,
        counts=ReconciliationCounts(
            payments=sum(1 for s in sources if s.source_type == "payment"),
            refunds=sum(1 for s in sources if s.source_type == "refund"),
            postings=sum(1 for p in postings if start <= p.occurred_at < end),
        ),
        mismatches=result.mismatches,
    )
    run, previous = repo.upsert_run(
        session, run_date=day, status=result.status, summary=summary.model_dump(mode="json")
    )
    log.info("ledger.reconciled", run_date=str(day), status=result.status, mismatches=len(result.mismatches))
    if result.mismatches:
        _alert(session, run, summary, previous_status=previous)
    return _out(run)


def _alert(session: Session, run: repo.Run, summary: ReconciliationSummary, *, previous_status: str | None) -> None:
    mismatches = [m.model_dump(mode="json") for m in summary.mismatches]
    audit.record(
        session,
        action="ledger.reconciliation_mismatched",
        entity_type="reconciliation_run",
        entity_id=run.id,
        before={"status": previous_status} if previous_status else None,
        after={"run_date": str(run.run_date), "mismatches": mismatches},
    )
    log.error("ledger.reconciliation_mismatched", run_date=str(run.run_date), mismatches=len(mismatches))
    # The same findings are emailed once; a rerun that finds something different emails again.
    digest = hashlib.sha256(json.dumps(mismatches, sort_keys=True).encode()).hexdigest()[:16]
    shown = summary.mismatches[:MAX_MISMATCHES_IN_EMAIL]
    lines = [f"- {m.kind}: {m.message}" for m in shown]
    if len(summary.mismatches) > len(shown):
        lines.append(f"... and {len(summary.mismatches) - len(shown)} more")
    title = f"Ledger reconciliation for {run.run_date} found {len(summary.mismatches)} mismatch(es)"
    body = "\n".join([f"The ledger does not agree with payments and refunds for {run.run_date} (UTC):", *lines])
    admins = repo.admin_emails(session)
    if not admins:
        log.error("ledger.reconciliation_no_admin", run_date=str(run.run_date))
    for email in admins:
        enqueue_email(
            session,
            to=email,
            template="base",
            context={"title": title, "body": body},
            dedupe_key=f"ledger_reconciliation:{run.run_date}:{digest}:{email}",
        )


def run_now(session: Session, day: date, *, now: datetime, actor_id: int | None) -> ReconciliationRunOut:
    """The admin "run reconciliation" action: reconcile, audit, commit."""
    if day > now.date():
        raise AppError("date_in_future", "Only today or past days can be reconciled", field="date")
    out = reconcile(session, day, now=now)
    audit.record(
        session,
        action="ledger.reconciliation_run",
        entity_type="reconciliation_run",
        entity_id=out.id,
        actor_id=actor_id,
        after={"run_date": str(day), "status": out.status, "mismatches": len(out.summary.mismatches)},
    )
    session.commit()
    return out


def scheduled_day(bucket: object, *, now: datetime) -> date:
    """The day a daily periodic job reconciles: the day before the one its bucket (days since
    the epoch, from the worker) started, i.e. the last complete UTC day. Deriving it from the
    bucket keeps a late or retried job on the same date."""
    if isinstance(bucket, int) and not isinstance(bucket, bool):
        return date(1970, 1, 1) + timedelta(days=bucket - 1)
    return now.date() - timedelta(days=1)


def list_runs(
    session: Session, *, status: ReconciliationStatus | None, after: str | None, limit: int | None
) -> Page[ReconciliationRunOut]:
    size = clamp_limit(limit)
    cursor = decode_cursor(after)
    before: date | None = None
    if cursor is not None:
        try:
            if len(cursor) != 1:
                raise ValueError
            before = date.fromisoformat(str(cursor[0]))
        except ValueError as exc:
            raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after") from exc
    rows = repo.list_runs(session, before=before, status=status, limit=size + 1)
    page, more = rows[:size], len(rows) > size
    return Page[ReconciliationRunOut](
        items=[_out(r) for r in page],
        next_cursor=encode_cursor(page[-1].run_date.isoformat()) if more else None,
    )
