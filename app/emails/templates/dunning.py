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
        # The account page shows the pending payment and runs the bank's check
        # (stripe.confirmCardPayment with the payment's client secret).
        subject = f"Confirm your payment for {product}"
        problem = f"Your bank needs you to confirm the {amount} payment for {product} before it can go through."
        ask = "Confirm the payment from your account page (or switch to another card) to keep your subscription."
        action = "Confirm payment"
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
