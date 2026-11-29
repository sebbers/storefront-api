"""The refund email template."""

from app.emails import load_template


def test_partial_refund_email() -> None:
    subject, text, html = load_template("refund")(
        {
            "order_number": "SF-10001",
            "customer_name": "Ada",
            "currency": "USD",
            "amount_cents": 1250,
            "refunded_total_cents": 2250,
            "fully": False,
            "order_url": "https://shop.example/account/orders/SF-10001",
        }
    )
    assert subject == "Refund of $12.50 for order SF-10001"
    assert "Hi Ada," in text and "$22.50" in text and "deactivated" not in text
    assert "https://shop.example/account/orders/SF-10001" in html


def test_full_refund_email_mentions_keys_and_escapes() -> None:
    _, text, html = load_template("refund")(
        {"order_number": "SF-1", "customer_name": "<b>Eve</b>", "amount_cents": 500, "fully": True}
    )
    assert "fully refunded" in text and "license keys" in text
    assert "<b>Eve</b>" not in html and "&lt;b&gt;" in html
