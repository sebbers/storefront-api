"""Receipt for a paid checkout or redemption order: items, totals, license keys, downloads.

Renewal and invoice orders never get this template (fulfilment.SENDS_RECEIPT)."""

from html import escape
from typing import Any

from app.domain.money import Money


def _money(cents: Any, currency: str) -> str:
    return str(Money(int(cents), currency))


def render(context: dict[str, Any]) -> tuple[str, str, str]:
    number = str(context["order_number"])
    currency = str(context.get("currency", "USD"))
    items: list[dict[str, Any]] = list(context.get("items", []))
    keys: list[dict[str, Any]] = list(context.get("license_keys", []))
    downloads: list[dict[str, Any]] = list(context.get("downloads", []))
    redemption = context.get("kind") == "redemption"
    subject = f"Your order {number} is ready" if redemption else f"Your receipt for order {number}"
    thanks = f"Your redeemed order {number} is ready." if redemption else f"Thanks for your order {number}."

    totals = [("Subtotal", context.get("subtotal_cents", 0))]
    if int(context.get("discount_cents", 0)):
        totals.append(("Discount", -int(context["discount_cents"])))
    if int(context.get("tax_cents", 0)):
        totals.append(("Tax", context["tax_cents"]))
    totals.append(("Total", context.get("total_cents", 0)))

    name = str(context.get("customer_name") or "").strip()
    lines = [f"Hi {name}," if name else "Hi,", thanks, ""]
    lines += [f"{i['quantity']} x {i['product_name']}  {_money(i['line_total_cents'], currency)}" for i in items]
    lines += [""] + [f"{label}: {_money(cents, currency)}" for label, cents in totals]
    if keys:
        lines += ["", "License keys:"] + [f"{k['product_name']}: {k['key']}" for k in keys]
    if context.get("keys_pending"):
        lines += ["", "Some license keys are on their way: we'll email you as soon as they're assigned."]
    if downloads:
        lines += ["", "Downloads:"] + [f"{d['product_name']}: {d['url']}" for d in downloads]
    lines += ["", f"View your order: {context.get('order_url', '')}"]
    text = "\n".join(lines)

    rows = "".join(
        f"<tr><td>{escape(str(i['quantity']))} &times; {escape(str(i['product_name']))}</td>"
        f'<td style="text-align:right">{escape(_money(i["line_total_cents"], currency))}</td></tr>'
        for i in items
    )
    total_rows = "".join(
        f'<tr><td>{escape(label)}</td><td style="text-align:right">{escape(_money(cents, currency))}</td></tr>'
        for label, cents in totals
    )
    keys_html = (
        "<h3>License keys</h3><ul>"
        + "".join(f"<li>{escape(str(k['product_name']))}: <code>{escape(str(k['key']))}</code></li>" for k in keys)
        + "</ul>"
        if keys
        else ""
    )
    pending_html = (
        "<p>Some license keys are on their way: we'll email you as soon as they're assigned.</p>"
        if context.get("keys_pending")
        else ""
    )
    downloads_html = (
        "<h3>Downloads</h3><ul>"
        + "".join(f'<li><a href="{escape(str(d["url"]))}">{escape(str(d["product_name"]))}</a></li>' for d in downloads)
        + "</ul>"
        if downloads
        else ""
    )
    html = (
        '<div style="font-family:system-ui,sans-serif;max-width:560px;margin:0 auto;color:#111827">'
        f"<h2>{escape(thanks)}</h2>"
        f'<table style="width:100%">{rows}</table><hr><table style="width:100%">{total_rows}</table>'
        f"{keys_html}{pending_html}{downloads_html}"
        f'<p><a href="{escape(str(context.get("order_url", "")))}">View your order</a></p></div>'
    )
    return subject, text, html
