"""Admin alert: a paid order is waiting for license keys because the pool ran out."""

from typing import Any

from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    number = str(context["order_number"])
    items: list[dict[str, Any]] = list(context.get("items", []))
    subject = f"License keys needed for order {number}"
    paragraphs = [
        f"Order {number} is paid, but the license key pool ran out before every item got a key.",
        *[f"{i['product_name']}: {i['missing']} key(s) missing" for i in items],
        "Load more keys for these products, then assign them to the order.",
    ]
    text, html = layout(subject, paragraphs, ("Open the order", str(context.get("admin_url", ""))))
    return subject, text, html
