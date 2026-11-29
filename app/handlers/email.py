"""The send_email job: render the template and hand it to the configured backend."""

import smtplib
from email.message import EmailMessage
from typing import Any

import httpx
import structlog
from sqlalchemy.orm import Session

from app.clock import Clock
from app.config import get_settings
from app.emails import load_template
from app.jobs.registry import handler

log = structlog.get_logger()
outbox: list[dict[str, str]] = []  # console backend keeps the last messages (dev and tests)


@handler("send_email")
def send_email(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    settings = get_settings()
    subject, text, html = load_template(payload["template"])(payload["context"])
    to = payload["to"]
    if settings.email_backend == "smtp":
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = settings.email_from, to, subject
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
            smtp.send_message(msg)
    elif settings.email_backend == "resend":
        res = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json={
                "from": settings.email_from,
                "to": [to],
                "subject": subject,
                "text": text,
                "html": html,
            },
            timeout=10,
        )
        res.raise_for_status()
    else:
        outbox.append({"to": to, "subject": subject, "text": text})
        del outbox[:-50]
        log.info("email.console", to=to, subject=subject)
