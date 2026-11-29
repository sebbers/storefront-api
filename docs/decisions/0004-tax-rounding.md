# 0004: Sales tax is rounded per line, half-up

**Decision:** each order line's tax is `(line subtotal - line discount) x rate_bps / 10000`,
rounded half-up to the cent (`Money.bps`, see 0001). The order's tax is the sum of its lines'
tax. Every line stores its own `tax_cents`, `tax_rate_bps` and `tax_jurisdiction` snapshot.

**Options considered:**

- *Per order:* sum the taxable amounts, apply the rate once, round once. This is at most one
  rounding error per order instead of one per line, so it can differ from the per-line total
  by up to half a cent per line (three $0.10 lines at 7.25%: per line 1+1+1 = 3 cents, per
  order 2 cents). To store tax on each line we would then have to allocate the order's tax
  back to the lines, and a refund of one line would have to undo an allocation rather than a
  number the customer saw on the receipt.
- *Per unit:* round the tax on one unit, multiply by quantity. Inflates the rounding error by
  the quantity (100 x $0.05 at 7.25%: 0 cents per unit, so 0 tax on $5.00).
- *Per line* (chosen).

**Why per line:**

- **Each line is self-contained.** `order_items.line_total_cents = subtotal - discount + tax`
  is a CHECK constraint, and the line's tax is exactly what its own taxable amount and rate
  produce. No allocation step, no "which line gets the extra cent".
- **Refunds and reports work on lines.** A refund of one line reverses that line's tax; the
  tax report sums `order_items.tax_cents` per jurisdiction. A per-order rounding would leave a
  residue that belongs to no line.
- **Mixed rates are possible later.** If product taxability ever differs (some lines exempt,
  some at a reduced rate), per-order rounding stops being well defined; per-line already is.
- **It's what the receipt shows.** Customers and auditors can check each line by hand.

The cost is that an order's tax can differ from `round(order_taxable x rate)` by a few cents on
large carts. US states accept either method if applied consistently; we apply this one
everywhere (quote, checkout, renewals, usage invoices all call `quote_tax`).

**Which date's rate:** the UTC calendar date of `now` when the order is priced. Rates are
`daterange [from, to)`, so a rate change on the 15th applies to orders priced from 00:00 UTC
on the 15th.

## Related: refunds in the tax report

`GET /admin/tax/report` sums line `tax_cents` of paid orders by jurisdiction and UTC month of
`paid_at`. Refunds in this schema are amounts against a payment, not against lines, so the
report treats a refund as a fraction of the order: each line's refunded tax is
`round_half_up(line_tax x refunded / order_total)`, using succeeded refunds only, capped at the
order total. Refunded tax is counted against the month of the original sale, which keeps the
report a pure function of the orders in the range (refunds lack a "succeeded at" timestamp).
The downside: a past month's net figure goes down when a later refund succeeds, so a filed
month should be exported, not re-run.
