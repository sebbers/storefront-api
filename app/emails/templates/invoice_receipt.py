"""A usage invoice was paid. Context: customer_name, period (YYYY-MM), order_number, total,
order_url. Sent once per invoice order from usage's "order.paid" handling (dedupe
"receipt:<order id>", the same key fulfilment uses for checkout receipts), because
fulfilment.mark_order_paid sends no receipt for invoice orders."""

from typing import Any

from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    period = str(context.get("period", ""))
    total = str(context.get("total", ""))
    number = str(context.get("order_number", ""))
    name = str(context.get("customer_name") or "").strip()
    subject = f"Receipt for your {period} usage invoice ({total})"
    paragraphs = [
        f"Hi {name}," if name else "Hi,",
        f"We charged {total} for your usage in {period} (order {number}). Thanks!",
    ]
    text, html = layout(subject, paragraphs, ("View invoice", str(context.get("order_url", ""))))
    return subject, text, html
