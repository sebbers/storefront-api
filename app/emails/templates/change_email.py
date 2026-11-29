"""Sent to the NEW address when a user asks to change their email. Context: url, name, new_email."""

from typing import Any

from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    name = str(context.get("name") or "there")
    subject = "Confirm your new email address"
    text, html = layout(
        subject,
        [
            f"Hi {name},",
            f"Confirm that {context['new_email']} should become the email address for your Storefront account.",
            "Nothing changes until you confirm. The link works once and expires in 24 hours.",
            "If you didn't ask for this, ignore this email.",
        ],
        action=("Confirm new email", str(context["url"])),
    )
    return subject, text, html
