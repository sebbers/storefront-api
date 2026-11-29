"""Sent three days before a free trial converts. Context: product_name, trial_ends_at (ISO),
amount_cents, currency, url."""

from datetime import datetime
from typing import Any

from app.domain.money import Money
from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    product = str(context.get("product_name") or "your subscription")
    ends = datetime.fromisoformat(str(context["trial_ends_at"])).strftime("%B %-d, %Y")
    amount = str(Money(int(context.get("amount_cents", 0)), str(context.get("currency", "USD"))))
    subject = f"Your {product} trial ends on {ends}"
    text, html = layout(
        subject,
        [
            "Hi,",
            f"Your free trial of {product} ends on {ends}. We'll then charge {amount} (plus any tax) "
            "to the card on your account.",
            "Nothing to do if you'd like to continue. To stop, cancel before the trial ends.",
        ],
        action=("Manage subscription", str(context["url"])),
    )
    return subject, text, html
