"""Sent by "forgot password". Context: url, name."""

from typing import Any

from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    name = str(context.get("name") or "there")
    subject = "Reset your password"
    text, html = layout(
        subject,
        [
            f"Hi {name},",
            "Someone asked to reset the password for your Storefront account.",
            "The link works once and expires in 1 hour. Resetting signs you out everywhere else.",
            "If it wasn't you, ignore this email: your password stays the same.",
        ],
        action=("Choose a new password", str(context["url"])),
    )
    return subject, text, html
