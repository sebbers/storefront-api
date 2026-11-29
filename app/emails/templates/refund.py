"""Refund confirmation: how much went back, and whether the order is now fully refunded."""

from typing import Any

from app.domain.money import Money
from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    number = str(context["order_number"])
    currency = str(context.get("currency", "USD"))
    amount = str(Money(int(context["amount_cents"]), currency))
    name = str(context.get("customer_name") or "").strip()
    subject = f"Refund of {amount} for order {number}"
    paragraphs = [
        f"Hi {name}," if name else "Hi,",
        f"We've refunded {amount} for order {number}. It usually reaches your account in 5 to 10 business days.",
    ]
    if context.get("fully"):
        paragraphs.append("The order is now fully refunded, and its license keys have been deactivated.")
    else:
        total = str(Money(int(context.get("refunded_total_cents", context["amount_cents"])), currency))
        paragraphs.append(f"In total, {total} of this order has been refunded.")
    text, html = layout(subject, paragraphs, ("View your order", str(context.get("order_url", ""))))
    return subject, text, html
