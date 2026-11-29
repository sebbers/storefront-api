"""A renewal charge didn't go through. Sent after every failed attempt while the subscription
is past due. Context: name, product_name, amount_cents, currency, reason (a decline code,
"authentication_required" or "no_payment_method"), attempt, next_retry_at (ISO), url."""

from datetime import datetime
from typing import Any

from app.domain.money import Money
from app.emails.templates.base import layout


def _date(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%B %-d, %Y")


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    name = str(context.get("name") or "there")
    product = str(context.get("product_name") or "your subscription")
    amount = str(Money(int(context.get("amount_cents", 0)), str(context.get("currency", "USD"))))
    reason = str(context.get("reason") or "")
    next_retry = context.get("next_retry_at")
    if reason == "authentication_required":
        # There's no way to complete the bank's check for an off-session renewal from the
        # account pages yet, so this reads like a decline: ask for another card.
        subject = f"Your payment for {product} didn't go through"
        problem = (
            f"We couldn't charge {amount} for {product}: your bank asked for an extra verification"
            " step that can't be completed for an automatic renewal."
        )
        ask = "Update your card (or ask your bank to allow the payment) to keep your subscription."
        action = "Update card"
    elif reason == "no_payment_method":
        subject = f"Add a card to keep {product}"
        problem = f"We couldn't renew {product} ({amount}) because there's no card on your account."
        ask = "Add a card to keep your subscription."
        action = "Add a card"
    else:
        subject = f"Your payment for {product} didn't go through"
        problem = f"We couldn't charge {amount} for {product}: your card was declined."
        ask = "Update your card to keep your subscription."
        action = "Update card"
    retry = f"We'll try again on {_date(str(next_retry))}." if next_retry else ""
    paragraphs = [f"Hi {name},", problem, " ".join(p for p in (ask, retry) if p)]
    text, html = layout(subject, paragraphs, action=(action, str(context["url"])))
    return subject, text, html
