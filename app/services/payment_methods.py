"""Saved cards: add one through a SetupIntent, pick the default, remove one.

Card data never touches our server: the browser confirms the SetupIntent with the provider,
then tells us the resulting payment method id; we fetch its display details (brand, last4,
expiry) from the provider and store those.

The provider is called outside database transactions, as everywhere else.
"""

from datetime import datetime

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.errors import AppError, Conflict, NotFound
from app.jobs.queue import enqueue
from app.payments.provider import CardDetails, PaymentProvider, ProviderError, SetupIntent
from app.repositories import payment_methods as repo
from app.repositories import subscriptions as subs_repo
from app.repositories.payment_methods import PaymentMethod

log = structlog.get_logger()


def _provider_error(exc: ProviderError) -> AppError:
    return AppError("payment_provider_error", "The payment provider couldn't complete the request", status=502)


def list_methods(session: Session, user_id: int) -> list[PaymentMethod]:
    return repo.list_for_user(session, user_id)


def ensure_customer(session: Session, provider: PaymentProvider, user_id: int) -> str:
    """The user's provider customer, created on first use with the idempotency key commerce
    uses ("customer:<user_id>"), so checkout and this flow always agree on one customer."""
    email, name, customer_id = repo.customer(session, user_id)
    session.commit()
    if customer_id:
        return customer_id
    try:
        created = provider.create_customer(email=email, name=name, idempotency_key=f"customer:{user_id}")
    except ProviderError as exc:
        raise _provider_error(exc) from exc
    stored = repo.set_customer_id(session, user_id, created)
    session.commit()
    return stored


def create_setup_intent(session: Session, provider: PaymentProvider, user_id: int, *, request_key: str) -> SetupIntent:
    """The SetupIntent of the add-a-card flow. Cards only: saved payment methods are cards
    (`add` stores a card's brand and last4, and renewals charge it off-session)."""
    customer_id = ensure_customer(session, provider, user_id)
    try:
        return provider.create_setup_intent(
            customer_id=customer_id,
            idempotency_key=f"setup:{user_id}:{request_key}",
            metadata={"user_id": str(user_id)},
            payment_method_types=["card"],
        )
    except ProviderError as exc:
        raise _provider_error(exc) from exc


_NOT_REPORTED = object()


def _check_owner(session: Session, user_id: int, card: CardDetails) -> None:
    """The card must be attached to this user's provider customer (it went through a
    SetupIntent we made for them); otherwise off-session renewals on it fail, and it may be
    someone else's card. A card the provider reports as attached to another customer, or to
    none, is refused. Providers whose CardDetails don't carry `customer_id` yet can't be
    checked; that is logged (see the payments provider protocol)."""
    owner = getattr(card, "customer_id", _NOT_REPORTED)
    if owner is _NOT_REPORTED:
        log.warning("payment_method.owner_unchecked", user_id=user_id, provider_payment_method_id=card.id)
        return
    _, _, customer_id = repo.customer(session, user_id)
    session.commit()
    if not customer_id or owner != customer_id:
        log.warning("payment_method.wrong_customer", user_id=user_id, provider_payment_method_id=card.id)
        raise AppError(
            "payment_method_not_yours",
            "This payment method wasn't set up for your account",
            field="provider_payment_method_id",
            status=422,
        )


def add(
    session: Session, provider: PaymentProvider, user_id: int, provider_payment_method_id: str, *, now: datetime
) -> PaymentMethod:
    """Save a card the browser just confirmed. The first card becomes the default. Adding the
    same card again returns it (and a card removed earlier comes back)."""
    try:
        card = provider.get_payment_method(provider_payment_method_id)
    except ProviderError as exc:
        raise _provider_error(exc) from exc
    _check_owner(session, user_id, card)
    repo.lock_user(session, user_id)
    existing = repo.by_provider_id(session, card.id)
    if existing is not None and existing.user_id != user_id:
        raise Conflict("payment_method_taken", "This payment method belongs to another account")
    if existing is not None and existing.detached_at is None:
        session.commit()
        return existing
    make_default = repo.default_for_user(session, user_id) is None
    if existing is not None:
        pm = repo.reattach(
            session,
            existing.id,
            brand=card.brand,
            last4=card.last4,
            exp_month=card.exp_month,
            exp_year=card.exp_year,
            is_default=make_default,
        )
    else:
        pm = repo.insert(
            session,
            user_id=user_id,
            provider=provider.name,
            provider_payment_method_id=card.id,
            brand=card.brand,
            last4=card.last4,
            exp_month=card.exp_month,
            exp_year=card.exp_year,
            is_default=make_default,
            now=now,
        )
    audit.record(
        session,
        action="payment_method.added",
        entity_type="payment_method",
        entity_id=pm.id,
        actor_id=user_id,
        after={"brand": pm.brand, "last4": pm.last4, "is_default": pm.is_default},
    )
    session.commit()
    log.info("payment_method.added", user_id=user_id, payment_method_id=pm.id, default=pm.is_default)
    return pm


def set_default(session: Session, user_id: int, payment_method_id: int) -> PaymentMethod:
    repo.lock_user(session, user_id)
    pm = repo.get_for_user(session, payment_method_id, user_id)
    if pm is None:
        raise NotFound("payment_method")
    if not pm.is_default:
        repo.set_default(session, user_id, pm.id)
        audit.record(
            session,
            action="payment_method.default",
            entity_type="payment_method",
            entity_id=pm.id,
            actor_id=user_id,
            after={"is_default": True},
        )
    session.commit()
    updated = repo.get(session, pm.id)
    assert updated is not None
    return updated


DETACH_JOB = "payment_method_detach"


def remove(session: Session, provider: PaymentProvider, user_id: int, payment_method_id: int, *, now: datetime) -> None:
    """Remove a card. Live subscriptions on it move to another card (the default, or the
    newest other one); with no other card, 409 `payment_method_in_use`. If it was the default,
    another card becomes the default.

    The check and the removal happen in ONE transaction under the user's lock, so two removals
    at once serialise: the second sees the first card already gone, and can't leave a live
    subscription without a card. The provider detach runs after the commit (never inside a
    transaction); if it fails, a job retries it (the card is already unusable here)."""
    repo.lock_user(session, user_id)
    pm = repo.get_for_user(session, payment_method_id, user_id)
    if pm is None:
        raise NotFound("payment_method")
    others = [m for m in repo.list_for_user(session, user_id) if m.id != pm.id]
    using = subs_repo.live_using_payment_method(session, pm.id)
    if using and not others:
        raise Conflict(
            "payment_method_in_use",
            "A subscription is charged to this card: add another card before removing it",
        )
    replacement = next((m for m in others if m.is_default), others[0] if others else None)
    repo.detach(session, pm.id, now=now)
    moved = 0
    if replacement is not None:
        if pm.is_default:
            repo.set_default(session, user_id, replacement.id)
        moved = subs_repo.move_payment_method(session, pm.id, replacement.id, now=now)
    audit.record(
        session,
        action="payment_method.removed",
        entity_type="payment_method",
        entity_id=pm.id,
        actor_id=user_id,
        before={"is_default": pm.is_default},
        after={
            "detached_at": now,
            "replacement_id": replacement.id if replacement else None,
            "subscriptions_moved": moved,
        },
    )
    session.commit()
    log.info("payment_method.removed", user_id=user_id, payment_method_id=pm.id, subscriptions_moved=moved)

    try:
        provider.detach_payment_method(pm.provider_payment_method_id)
    except ProviderError as exc:
        log.warning("payment_method.detach_deferred", payment_method_id=pm.id, code=exc.code)
        enqueue(session, DETACH_JOB, {"payment_method_id": pm.id}, dedupe_key=f"{DETACH_JOB}:{pm.id}:{now.isoformat()}")
        session.commit()


def detach_at_provider(session: Session, provider: PaymentProvider, payment_method_id: int) -> bool:
    """The payment_method_detach job: retry a provider detach that failed during removal.
    Does nothing if the card was added back meanwhile. Raises ProviderError so the queue
    retries. Returns True if it called the provider."""
    pm = repo.get(session, payment_method_id)
    session.commit()
    if pm is None or pm.detached_at is None:
        return False
    provider.detach_payment_method(pm.provider_payment_method_id)
    return True
