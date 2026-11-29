"""Sent once an account's email is confirmed (or on first sign-in with GitHub). Context: url, name."""

from typing import Any

from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    name = str(context.get("name") or "there")
    subject = "Welcome to Storefront"
    text, html = layout(
        subject,
        [
            f"Hi {name},",
            "Your account is ready. Your orders, license keys and subscriptions will all be in your account.",
        ],
        action=("Go to your account", str(context["url"])),
    )
    return subject, text, html
