"""A subscription ended. Context: name, product_name, reason ("canceled_at_period_end",
"retries_exhausted", "admin_canceled"), ended_at (ISO), url."""

from datetime import datetime
from typing import Any

from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    name = str(context.get("name") or "there")
    product = str(context.get("product_name") or "your subscription")
    reason = str(context.get("reason") or "")
    ended = datetime.fromisoformat(str(context["ended_at"])).strftime("%B %-d, %Y")
    subject = f"Your {product} subscription has ended"
    if reason == "retries_exhausted":
        why = f"We couldn't collect the renewal payment for {product} after several tries, so it ended on {ended}."
    elif reason == "canceled_at_period_end":
        why = f"As you asked, {product} ended at the end of its billing period on {ended}."
    else:
        why = f"{product} was canceled on {ended}."
    text, html = layout(
        subject,
        [f"Hi {name},", why, "You won't be charged again. You can subscribe again at any time."],
        action=("View your subscriptions", str(context["url"])),
    )
    return subject, text, html
