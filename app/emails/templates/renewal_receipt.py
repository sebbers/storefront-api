"""A renewal was paid. Context: name, product_name, order_number, amount_cents, currency,
period_start (ISO), period_end (ISO), url. Sent once per renewal order (dedupe
"receipt:<order id>", shared with fulfilment's generic receipt)."""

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
    start, end = _date(str(context["period_start"])), _date(str(context["period_end"]))
    subject = f"Your {product} subscription has renewed"
    paragraphs = [
        f"Hi {name},",
        f"We charged {amount} for {product}, covering {start} to {end}.",
        f"Order {context.get('order_number', '')}. Thanks for staying with us.",
    ]
    text, html = layout(subject, paragraphs, action=("View your subscriptions", str(context["url"])))
    return subject, text, html
