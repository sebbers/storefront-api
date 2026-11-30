"""A comp subscription (from a redeem code or an admin grant) reached its period end with no
card on file, so it ended quietly; this invites the customer to subscribe. Context: name,
product_name, ended_at (ISO), amount_cents, currency, interval, url."""

from datetime import datetime
from typing import Any

from app.domain.money import Money
from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    name = str(context.get("name") or "there")
    product = str(context.get("product_name") or "your plan")
    ended = datetime.fromisoformat(str(context["ended_at"])).strftime("%B %-d, %Y")
    amount = int(context.get("amount_cents") or 0)
    interval = str(context.get("interval") or "month")
    subject = f"Your free {product} access has ended"
    price = f" for {Money(amount, str(context.get('currency') or 'USD'))} a {interval}" if amount else ""
    text, html = layout(
        subject,
        [
            f"Hi {name},",
            f"Your complimentary access to {product} ended on {ended}. Nothing was charged.",
            f"If you'd like to keep using {product}, you can subscribe{price} at any time.",
        ],
        action=("Subscribe", str(context["url"])),
    )
    return subject, text, html
