"""Email: always sent from the job queue, never inside a request.

    enqueue_email(session, to="a@b.com", template="receipt", context={...}, dedupe_key=...)

Templates live in app/emails/templates/<name>.py, each defining
`render(context) -> (subject, text_body, html_body)`. Add a file per template.
"""

import importlib
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.jobs.queue import enqueue

Renderer = Callable[[dict[str, Any]], tuple[str, str, str]]


def load_template(name: str) -> Renderer:
    module = importlib.import_module(f"app.emails.templates.{name}")
    render: Renderer = module.render
    return render


def enqueue_email(
    session: Session,
    *,
    to: str,
    template: str,
    context: dict[str, Any],
    dedupe_key: str | None = None,
) -> int | None:
    load_template(template)  # fail now, in the caller's transaction, if the template is missing
    return enqueue(
        session,
        "send_email",
        {"to": to, "template": template, "context": context},
        dedupe_key=f"email:{dedupe_key}" if dedupe_key else None,
    )
