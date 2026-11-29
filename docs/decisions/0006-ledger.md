# 0006: A double-entry ledger, append-only, reconciled daily

**Decision:** every movement of money (a succeeded payment, a succeeded refund) is posted as one
balanced double-entry transaction in `ledger_transactions` / `ledger_entries`. Entries are never
changed or deleted; mistakes are corrected by posting a reversing transaction. A daily job
reconciles the ledger against the `payments` and `refunds` tables and alerts the admins when they
disagree.

## Sign convention

One signed column, `amount_cents`: **positive = debit, negative = credit**. Every transaction's
entries sum to zero, so total debits always equal total credits.

| Account | Type | Grows with | Example entry |
|---|---|---|---|
| `cash:<provider>` (`cash:stripe`, `cash:fake`) | asset | debit | +10 725 on a payment |
| `revenue:checkout`, `revenue:subscriptions`, `revenue:usage` | revenue | credit | −10 000 |
| `refunds` | revenue, **contra** | debit | +4 662 on a refund |
| `liability:sales_tax_payable` | liability | credit | −725 on a payment, +338 on a refund |
| `suspense` | asset | debit | the difference when a payment doesn't match its order |

A payment of $107.25 for a checkout order of $100.00 + $7.25 tax:

```
cash:stripe                    +10 725
revenue:checkout               −10 000
liability:sales_tax_payable       −725
```

Refunding $50.00 of it credits cash and debits `refunds` and tax payable in proportion to the
order's net and tax (10 000 : 725), using `Money.allocate`, so the two shares always add up to
the refund:

```
cash:stripe                     −5 000
refunds                         +4 662
liability:sales_tax_payable       +338
```

The split is **cumulative**: allocate everything refunded on the order so far, minus what the
earlier refunds were allocated. Splitting each partial refund on its own rounds independently, so
many small refunds could together hand back more (or less) tax than was collected; the cumulative
split stays within a cent of the exact proportion at every step, and refunds adding up to the
order reverse its revenue and tax exactly.

Revenue goes to `revenue:subscriptions` for renewals and for checkouts where every line is
recurring, `revenue:usage` for usage invoices, and `revenue:checkout` otherwise. Refunds go to one
contra account rather than debiting revenue directly, so gross sales and refunds stay separately
visible (net revenue = revenue − refunds).

Why one signed column rather than `debit` / `credit` columns: the balance check is `sum() = 0`,
balances are `sum()`, and there is no row with both or neither side set. The API still says
`side: "debit" | "credit"` for people.

## Append-only, with reversing entries

Two triggers from migration 0008 enforce the rules in Postgres, not just in code:

- `ledger_entries_balance`, a **deferred** constraint trigger: a transaction's entries may be
  unbalanced while they are being inserted, but the COMMIT fails if they don't sum to zero.
- `ledger_entries_append_only`: every UPDATE or DELETE of an entry raises. (`ON DELETE RESTRICT`
  also stops a transaction with entries from being deleted.)

Why not let code fix entries in place: a ledger is evidence. If a posting was wrong, the history
must show what we believed and when we corrected it; an UPDATE erases exactly that. A reversing
transaction (the same entries with signs flipped, plus the correct posting) keeps both, and every
past trial balance stays reproducible (`GET /admin/ledger/trial-balance?as_of=`). It also makes
"who changed the books" a question the audit log never has to answer, because nobody can.

## Posting is idempotent and atomic with the money

- One transaction per source: `UNIQUE (source_type, source_id)`, inserted with
  `ON CONFLICT DO NOTHING`. A redelivered webhook, a rerun job, a second `payment.succeeded`
  event or the backfill racing live posting all post nothing new (tests cover each, including
  two connections posting the same payment at once).
- Subscribers (`app/handlers/ledger.py`) run **inside the event's transaction**. If posting
  fails, the payment's state change rolls back with it and the job retries, so money can't be
  recorded as received without a ledger transaction.
- `occurred_at` is the source's own time (the payment's or refund's last status change), not
  the posting time, so a backfilled posting lands on the day the money moved.
- A payment whose amount doesn't match its order total still balances: the difference goes to
  `suspense` and an audit row (`ledger.suspense_posted`) asks a person to look.
- Chart accounts are created on first use with `ON CONFLICT (code) DO NOTHING`, in a short
  transaction of their own. Creating them inside the posting transaction would leave an
  uncommitted row in the `UNIQUE (code)` index that every concurrent posting to that account
  would wait on until the whole webhook job committed (the license-key race test caught this).
- `POST /admin/ledger/backfill` posts any succeeded payment or refund that has no transaction,
  for history from before the ledger existed or after an incident.

## What reconciliation catches

For each UTC day (the daily job does yesterday; admins can run any past day with
`POST /admin/ledger/reconciliations/run`), with "succeeded that day" meaning status succeeded
and last status change in the day:

| Kind | Meaning |
|---|---|
| `cash_mismatch` | per provider, the ledger's net movement on `cash:<provider>` ≠ succeeded payments − succeeded refunds |
| `missing_posting` | a succeeded payment or refund has no ledger transaction (a subscriber that never ran, a row written outside the services) |
| `amount_mismatch` | the transaction moved a different amount, or through another provider's cash account, than the source says (e.g. a payment amount edited after posting) |
| `orphan_posting` | a transaction points at a payment/refund that doesn't exist or isn't succeeded (e.g. a payment later marked failed) |
| `timing_mismatch` | the transaction and its source fall on different days |

"Exactly one transaction per source" is half schema (the UNIQUE constraint makes two
impossible) and half reconciliation (zero is a `missing_posting`).

Each run is upserted into `reconciliation_runs` (`run_date` UNIQUE), so rerunning a day after a
fix replaces its result. A mismatched run writes an audit row and emails every admin; the email is
deduplicated on the findings, so rerunning with the same problems doesn't email again but new
findings do.

What it does **not** catch: disagreement between our `payments` table and the provider itself
(that needs the provider's balance transactions or payout reports, a later phase), and errors that
are consistent on both sides (a payment recorded at the wrong amount everywhere).
