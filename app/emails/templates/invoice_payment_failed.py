"""A usage invoice couldn't be charged: no saved card, or the card was declined."""

from typing import Any

from app.emails.templates.base import layout

_REASONS = {
    "no_payment_method": "We don't have a card on file for you.",
    "card_declined": "Your card was declined.",
    "authentication_required": "Your bank asked for the payment to be confirmed.",
}


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    period = str(context.get("period", ""))
    total = str(context.get("total", ""))
    number = str(context.get("order_number", ""))
    code = str(context.get("reason_code", ""))
    reason = _REASONS.get(code) or str(context.get("reason") or "The payment didn't go through.")
    name = str(context.get("customer_name") or "").strip()
    subject = f"We couldn't charge your {period} usage invoice ({total})"
    paragraphs = [
        f"Hi {name}," if name else "Hi,",
        f"Your usage invoice for {period} comes to {total} (order {number}), and we couldn't collect it. {reason}",
        "Add or update a card in your account and we'll take care of the rest.",
        f"Invoice details: {context.get('order_url', '')}",
    ]
    text, html = layout(subject, paragraphs, ("Update payment method", str(context.get("payment_methods_url", ""))))
    return subject, text, html
