"""Sent after registration and on "resend verification". Context: url, name."""

from typing import Any

from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    name = str(context.get("name") or "there")
    subject = "Confirm your email address"
    text, html = layout(
        subject,
        [
            f"Hi {name},",
            "Confirm this is your email address to finish setting up your Storefront account.",
            "The link works once and expires in 48 hours. If you didn't create an account, ignore this email.",
        ],
        action=("Confirm email", str(context["url"])),
    )
    return subject, text, html
