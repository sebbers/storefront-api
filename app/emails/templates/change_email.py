"""Two emails for an email change, both rendered here:

- the confirmation, sent to the NEW address when a user asks for the change.
  Context: url, name, new_email.
- the notice, sent to the OLD address once the change is applied (context has notice=True).
  Context: notice, name, old_email, new_email, url (the account page).
"""

from typing import Any

from app.emails.templates.base import layout


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    if context.get("notice"):
        return _notice(context)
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


def _notice(context: dict[str, Any]) -> tuple[str, str, str]:
    name = str(context.get("name") or "there")
    subject = "Your Storefront email address was changed"
    text, html = layout(
        subject,
        [
            f"Hi {name},",
            f"The email address for your Storefront account was changed from {context['old_email']}"
            f" to {context['new_email']}. Links sent to this address no longer work, and other"
            " devices were signed out.",
            "If you didn't make this change, reply to this email right away so we can secure your account.",
        ],
        action=("Open your account", str(context["url"])),
    )
    return subject, text, html
