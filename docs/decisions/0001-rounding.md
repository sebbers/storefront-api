# 0001: Money rounding is half-up on whole cents

**Decision:** amounts are integer cents. Percentages (discounts) and basis points (tax) are
computed with integer arithmetic and rounded half-up to the cent. Splitting an amount across
lines uses largest-remainder allocation so the parts always sum to the total.

**Options considered:**
- *Banker's rounding (half-even):* unbiased across many operations, which matters for ledgers
  that sum millions of rounded values. Customers and tax authorities expect half-up on a
  receipt, though, and a $0.005 tie rounding down on one receipt and up on the next is hard
  to explain.
- *Decimal everywhere:* avoids rounding until display, but every boundary (database, JSON,
  Stripe) wants integer cents, so we would round anyway, just later and less visibly.

**Why:** half-up matches what a customer computes by hand and what US sales-tax guidance
expects per line. Bias is irrelevant at this volume, and allocation removes the classic
"discount split across lines is off by a cent" bug.
