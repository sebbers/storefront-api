"""Shared layout for every email."""

from html import escape


def layout(title: str, paragraphs: list[str], action: tuple[str, str] | None = None) -> tuple[str, str]:
    text = "\n\n".join([*paragraphs, *([f"{action[0]}: {action[1]}"] if action else [])])
    button = (
        f'<p><a href="{escape(action[1])}" style="background:#111827;color:#fff;padding:10px 16px;'
        f'border-radius:6px;text-decoration:none">{escape(action[0])}</a></p>'
        if action
        else ""
    )
    body = "".join(f"<p>{escape(p)}</p>" for p in paragraphs)
    html = (
        '<div style="font-family:system-ui,sans-serif;max-width:560px;margin:0 auto;color:#111827">'
        f"<h2>{escape(title)}</h2>{body}{button}</div>"
    )
    return text, html


def render(context: dict[str, object]) -> tuple[str, str, str]:
    text, html = layout(str(context.get("title", "")), [str(context.get("body", ""))])
    return str(context.get("title", "")), text, html
