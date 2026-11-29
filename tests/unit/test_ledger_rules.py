"""The ledger's accounting rules, without a database."""

import pytest

from app.services import ledger
from app.services.ledger import Line, UnbalancedPosting


def as_dict(lines: list[Line]) -> dict[str, int]:
    return {line.account: line.amount_cents for line in lines}


@pytest.mark.parametrize(
    ("kind", "price_kinds", "account"),
    [
        ("checkout", ["one_time"], "revenue:checkout"),
        ("checkout", ["one_time", "recurring"], "revenue:checkout"),
        ("checkout", ["recurring"], "revenue:subscriptions"),
        ("checkout", ["recurring", "recurring"], "revenue:subscriptions"),
        ("checkout", [], "revenue:checkout"),
        ("renewal", ["recurring"], "revenue:subscriptions"),
        ("renewal", [], "revenue:subscriptions"),
        ("invoice", ["usage"], "revenue:usage"),
        ("redemption", ["one_time"], "revenue:checkout"),
    ],
)
def test_revenue_account_by_order_kind(kind: str, price_kinds: list[str], account: str) -> None:
    assert ledger.revenue_account(kind, price_kinds) == account


def test_revenue_account_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError):
        ledger.revenue_account("gift", [])


def test_payment_lines_split_net_and_tax() -> None:
    lines = ledger.payment_lines(
        provider="stripe",
        payment_cents=10_725,
        order_total_cents=10_725,
        order_tax_cents=725,
        revenue="revenue:checkout",
    )
    assert as_dict(lines) == {
        "cash:stripe": 10_725,
        "revenue:checkout": -10_000,
        "liability:sales_tax_payable": -725,
    }
    assert sum(line.amount_cents for line in lines) == 0


def test_payment_lines_without_tax_have_no_zero_entry() -> None:
    lines = ledger.payment_lines(
        provider="fake", payment_cents=4900, order_total_cents=4900, order_tax_cents=0, revenue="revenue:usage"
    )
    assert as_dict(lines) == {"cash:fake": 4900, "revenue:usage": -4900}


def test_overpayment_credits_suspense() -> None:
    lines = ledger.payment_lines(
        provider="stripe", payment_cents=1100, order_total_cents=1000, order_tax_cents=0, revenue="revenue:checkout"
    )
    assert as_dict(lines) == {"cash:stripe": 1100, "revenue:checkout": -1000, "suspense": -100}


def test_underpayment_debits_suspense() -> None:
    lines = ledger.payment_lines(
        provider="stripe", payment_cents=900, order_total_cents=1080, order_tax_cents=80, revenue="revenue:checkout"
    )
    assert as_dict(lines) == {
        "cash:stripe": 900,
        "revenue:checkout": -1000,
        "liability:sales_tax_payable": -80,
        "suspense": 180,
    }


def test_payment_must_be_positive() -> None:
    with pytest.raises(ValueError):
        ledger.payment_lines(
            provider="stripe", payment_cents=0, order_total_cents=0, order_tax_cents=0, revenue="revenue:checkout"
        )


def test_refund_lines_split_with_largest_remainder() -> None:
    lines = ledger.refund_lines(provider="stripe", refund_cents=5000, order_total_cents=10_725, order_tax_cents=725)
    # 5000 * 10000/10725 = 4662.004..., 5000 * 725/10725 = 337.99...: the leftover cent goes to tax.
    assert as_dict(lines) == {"cash:stripe": -5000, "refunds": 4662, "liability:sales_tax_payable": 338}


def test_full_refund_reverses_the_sale_exactly() -> None:
    lines = ledger.refund_lines(provider="stripe", refund_cents=10_725, order_total_cents=10_725, order_tax_cents=725)
    assert as_dict(lines) == {"cash:stripe": -10_725, "refunds": 10_000, "liability:sales_tax_payable": 725}


def test_refund_of_untaxed_order_is_all_net() -> None:
    lines = ledger.refund_lines(provider="fake", refund_cents=333, order_total_cents=1000, order_tax_cents=0)
    assert as_dict(lines) == {"cash:fake": -333, "refunds": 333}


@pytest.mark.parametrize("tax", [0, 1, 7, 99, 725, 999])
def test_refund_split_cents_always_add_up(tax: int) -> None:
    total = 10_000 + tax
    for refund in [1, 2, 3, 7, 50, 99, 101, 1234, 3333, 5000, total - 1, total]:
        net_share, tax_share = ledger.refund_split(refund, order_total_cents=total, order_tax_cents=tax)
        assert net_share + tax_share == refund
        assert net_share >= 0 and tax_share >= 0
        # Each share is within a cent of its exact proportion.
        assert abs(tax_share * total - refund * tax) < total


def test_many_partial_refunds_reverse_tax_exactly() -> None:
    """Split one at a time, 1-cent refunds would each go wholly to net or to tax and drift; the
    cumulative split keeps the running tax share within a cent of its exact proportion, and
    refunds adding up to the order reverse its tax exactly."""
    total, tax = 1007, 7
    tax_refunded = 0
    for refunded in range(total):
        net_share, tax_share = ledger.refund_split(
            1, order_total_cents=total, order_tax_cents=tax, already_refunded_cents=refunded
        )
        assert (net_share, tax_share) in ((1, 0), (0, 1))
        tax_refunded += tax_share
        assert abs(tax_refunded * total - (refunded + 1) * tax) * 2 <= total
    assert tax_refunded == tax


def test_uneven_partial_refunds_add_up_to_the_order() -> None:
    total, tax = 10_725, 725
    shares = []
    refunded = 0
    for amount in [3333, 3333, 3333, 726]:
        shares.append(
            ledger.refund_split(amount, order_total_cents=total, order_tax_cents=tax, already_refunded_cents=refunded)
        )
        refunded += amount
    assert sum(n for n, _ in shares) == 10_000
    assert sum(t for _, t in shares) == 725
    assert all(n + t == a for (n, t), a in zip(shares, [3333, 3333, 3333, 726], strict=True))


def test_refund_lines_use_the_cumulative_split() -> None:
    first = ledger.refund_lines(provider="fake", refund_cents=1, order_total_cents=3, order_tax_cents=1)
    second = ledger.refund_lines(
        provider="fake", refund_cents=1, order_total_cents=3, order_tax_cents=1, already_refunded_cents=1
    )
    third = ledger.refund_lines(
        provider="fake", refund_cents=1, order_total_cents=3, order_tax_cents=1, already_refunded_cents=2
    )
    taxes = [as_dict(x).get("liability:sales_tax_payable", 0) for x in (first, second, third)]
    assert sum(taxes) == 1


def test_balanced_rejects_lines_that_do_not_sum_to_zero() -> None:
    with pytest.raises(UnbalancedPosting):
        ledger.balanced([Line("cash:stripe", 100), Line("revenue:checkout", -99)])
    with pytest.raises(UnbalancedPosting):
        ledger.balanced([Line("cash:stripe", 0)])


def test_account_specs_and_normal_sides() -> None:
    assert ledger.account_spec("cash:paypal").type == "asset"
    assert ledger.account_spec("refunds").type == "revenue"
    assert ledger.account_spec("liability:sales_tax_payable").type == "liability"
    assert ledger.account_spec("suspense").type == "asset"
    with pytest.raises(ValueError):
        ledger.account_spec("cash:")
    with pytest.raises(ValueError):
        ledger.account_spec("misc")
    assert ledger.normal_side("cash:stripe", "asset") == "debit"
    assert ledger.normal_side("revenue:checkout", "revenue") == "credit"
    assert ledger.normal_side("refunds", "revenue") == "debit"  # contra-revenue
    assert ledger.normal_side("liability:sales_tax_payable", "liability") == "credit"
