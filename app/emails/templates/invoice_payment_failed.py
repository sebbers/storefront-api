"""A usage invoice couldn't be charged: no saved card, the card was declined, or the bank
wants the payment confirmed (3D Secure). Sent after the first charge and after each automatic
retry. Context: customer_name, period, order_number, total, reason_code, reason,
next_retry_at (ISO, or None), final (True after the last retry: the invoice is uncollectible),
payment_methods_url, invoices_url, order_url."""

from datetime import datetime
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
    next_retry = context.get("next_retry_at")
    final = bool(context.get("final"))
    invoices_url = str(context.get("invoices_url") or context.get("payment_methods_url", ""))
    subject = f"We couldn't charge your {period} usage invoice ({total})"
    if code == "authentication_required":
        subject = f"Confirm the payment for your {period} usage invoice ({total})"
    if final:
        status = (
            "We've tried several times and won't try again automatically. The invoice is still owed:"
            " you can pay it from your account at any time."
        )
    elif next_retry:
        when = datetime.fromisoformat(str(next_retry)).strftime("%B %-d, %Y")
        status = f"We'll try again on {when}. You can also pay it from your account now."
    else:
        status = "The invoice stays open until it's paid. You can pay it from your account at any time."
    paragraphs = [
        f"Hi {name}," if name else "Hi,",
        f"Your usage invoice for {period} comes to {total} (order {number}), and we couldn't collect it. {reason}",
        status,
        "To avoid this next month, keep a valid card in your account.",
        f"Invoice details: {context.get('order_url', '')}",
    ]
    action = "Confirm payment" if code == "authentication_required" else "Pay invoice"
    text, html = layout(subject, paragraphs, (action, invoices_url))
    return subject, text, html
