"""Receipt and license-key-shortage email templates."""

from app.emails import load_template

RECEIPT = {
    "order_number": "SF-10042",
    "customer_name": "Ada",
    "currency": "USD",
    "items": [
        {"product_name": "Editor Pro", "quantity": 2, "line_total_cents": 9800},
        {"product_name": "Theme <Pack>", "quantity": 1, "line_total_cents": 1000},
    ],
    "subtotal_cents": 11800,
    "discount_cents": 1000,
    "tax_cents": 725,
    "total_cents": 11525,
    "license_keys": [{"product_name": "Editor Pro", "key": "AAAA-BBBB"}],
    "downloads": [{"product_name": "Editor Pro", "url": "https://dl.example.com/e"}],
    "keys_pending": True,
    "order_url": "http://localhost:3000/account/orders/SF-10042",
}


def test_receipt_text_has_items_totals_keys_and_downloads() -> None:
    subject, body, html = load_template("receipt")(RECEIPT)
    assert subject == "Your receipt for order SF-10042"
    assert "2 x Editor Pro  $98.00" in body
    assert "Subtotal: $118.00" in body and "Discount: -$10.00" in body and "Tax: $7.25" in body
    assert "Total: $115.25" in body
    assert "Editor Pro: AAAA-BBBB" in body and "https://dl.example.com/e" in body
    assert "on their way" in body and RECEIPT["order_url"] in body
    assert "Theme &lt;Pack&gt;" in html and "<Pack>" not in html  # escaped
    assert "<code>AAAA-BBBB</code>" in html


def test_receipt_without_discount_tax_or_keys() -> None:
    ctx = {**RECEIPT, "discount_cents": 0, "tax_cents": 0, "license_keys": [], "downloads": [], "keys_pending": False}
    _, body, html = load_template("receipt")(ctx)
    assert "Discount" not in body and "Tax" not in body and "License keys" not in body
    assert "License keys" not in html and "Downloads" not in html


def test_shortage_alert() -> None:
    subject, body, html = load_template("license_key_shortage")(
        {
            "order_number": "SF-1",
            "items": [{"product_name": "Editor Pro", "missing": 2}],
            "admin_url": "http://x/admin/orders/SF-1",
        }
    )
    assert subject == "License keys needed for order SF-1"
    assert "Editor Pro: 2 key(s) missing" in body and "http://x/admin/orders/SF-1" in html
