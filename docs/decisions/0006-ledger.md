# 0006: A double-entry ledger, append-only, reconciled daily

**Decision:** every movement of money (a succeeded payment, a succeeded refund) is posted as one
balanced double-entry transaction in `ledger_transactions` / `ledger_entries`. Entries are never
changed or deleted; a mistake is to be corrected by posting new, reversing entries (the
correction workflow itself is a later phase, see below). A daily job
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

That guarantee needs the refunds of one order to be posted one at a time: the basis ("refunded
so far") is read from committed postings, so two partial refunds committing at once would both
split from the same basis. `post_refund` therefore locks the order row (`FOR UPDATE`) before it
reads the basis; a concurrent refund of the same order waits for the first to commit and then,
under READ COMMITTED, reads it. Refunds of different orders don't wait on each other.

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
must show what we believed and when we corrected it; an UPDATE erases exactly that. It also makes
"who changed the books" a question the audit log never has to answer, because nobody can.

**What exists today, and what doesn't.** There is no correction code path yet. The schema allows
one posting per source (`UNIQUE (source_type, source_id)`), so a corrected `('payment', id)`
posting can't be inserted next to the original. Until corrections land, a wrong posting stays
visible as a reconciliation mismatch (for example the `amount_mismatch` of a payment amount edited
after posting) and is resolved by a person, outside the ledger. The planned design:

- `reverse_and_repost(transaction_id)`: a transaction with `source_type = 'reversal'` keyed on the
  original transaction's id (so a posting can be reversed once), whose entries are the original's
  with signs flipped, plus a `source_type = 'correction'` transaction keyed on the reversal's id
  holding the corrected entries. Both carry the original's `occurred_at`, so the correction lands
  on the day the money moved.
- Reconciliation then sums every posting linked to a source (original + reversal + correction)
  instead of expecting exactly one, so a corrected source reconciles clean.

The schema also has gaps the ledger code can't close (it may not add migrations): header rows in
`ledger_transactions` are not append-only (an UPDATE of `occurred_at`, `source_id` or
`description`, or a DELETE of a header with no entries, is not rejected), and there is no index on
`ledger_transactions (occurred_at)` for the date-range reads. Both are requested from the schema
owner as a follow-up migration.

### Past trial balances: `as_of` and `known_at`

`GET /admin/ledger/trial-balance?as_of=` counts transactions by `occurred_at`, the time the money
moved. Because a backfill (or, later, a correction) posts with a past `occurred_at`, **the trial
balance as of a past date can change after it was first read**: that is a restatement, and it is
the right answer to "what were the balances at X, as we know them now". To reproduce a report as
it read at the time, add `known_at=` (filtering on `created_at`, when the posting was written):
`as_of=X&known_at=X` gives the same numbers whatever was posted after X. Without `as_of` every
posted transaction counts and the report is dated now.

## Posting is idempotent and atomic with the money

- One transaction per source: `UNIQUE (source_type, source_id)`, inserted with
  `ON CONFLICT DO NOTHING`. A redelivered webhook, a rerun job, a second `payment.succeeded`
  event or the backfill racing live posting all post nothing new (tests cover each, including
  two connections posting the same payment at once).
- Subscribers (`app/handlers/ledger.py`) run **inside the event's transaction**. If posting
  fails, the payment's state change rolls back with it and the job retries, so money can't be
  recorded as received without a ledger transaction (an end-to-end test runs the real worker
  with a failing posting and checks the order stays pending, then that the retry pays and posts).
- Only a source whose row says `succeeded` is posted. If an event runs ahead of its row (say
  `refund.succeeded` emitted before the refund's status flips), posting raises
  `SourceNotSucceeded`, which rolls the emitter back like any other posting failure, rather than
  booking money that hasn't moved and leaving it to surface later as an `orphan_posting`.
- `occurred_at` is the source's own time (the payment's or refund's last status change), not
  the posting time, so a backfilled posting lands on the day the money moved.
- A payment whose amount doesn't match its order total still balances: the difference goes to
  `suspense` and an audit row (`ledger.suspense_posted`) asks a person to look.
- Chart accounts are created on first use with `ON CONFLICT (code) DO NOTHING`, in a short
  transaction of their own. Creating them inside the posting transaction would leave an
  uncommitted row in the `UNIQUE (code)` index that every concurrent posting to that account
  would wait on until the whole webhook job committed (the license-key race test caught this).
- `POST /admin/ledger/backfill` posts any succeeded payment or refund that has no transaction,
  for history from before the ledger existed or after an incident. Each source posts in its own
  savepoint, so one bad historical row (missing order, an order kind with no revenue account, a
  source no longer succeeded) is rolled back alone and listed in the response's `failed`, and the
  work commits every 500 sources with an audit row per batch, so a long history is many short
  transactions rather than one huge one checked by the deferred trigger at a single commit.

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

Sources and postings are read **in one SQL statement**, so they come from one snapshot even
under READ COMMITTED. Read in two statements, a webhook committing between them (likely when an
admin reconciles today, possible at midnight for the daily job) would look like a posting with no
source or a source with no posting: a false mismatch, an audit row and an email to every admin.

"Exactly one transaction per source" is half schema (the UNIQUE constraint makes two
impossible) and half reconciliation (zero is a `missing_posting`).

Each run is upserted into `reconciliation_runs` (`run_date` UNIQUE), so rerunning a day after a
fix replaces its result. A mismatched run writes an audit row and emails every admin; the email is
deduplicated on the findings, so rerunning with the same problems doesn't email again but new
findings do.

What it does **not** catch: disagreement between our `payments` table and the provider itself
(that needs the provider's balance transactions or payout reports, a later phase), and errors that
are consistent on both sides (a payment recorded at the wrong amount everywhere).
