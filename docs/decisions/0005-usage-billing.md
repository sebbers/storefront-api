# 0005: Usage-based billing: idempotent ingestion, monthly invoice runs, graduated tiers

**Decision:** customers report usage as events against a meter. Each calendar month (UTC) an
invoice run bills every customer's unbilled events once: one invoice per customer per
period, priced with the meter's graduated tiers, turned into an order of kind `invoice`, and
charged off-session to the default saved card. Every step is idempotent, so the scheduler,
a retried job and an admin pressing "run" can overlap without billing or charging twice.

Code: `app/domain/tiers.py` (pure math), `app/services/usage.py` (ingestion, estimate,
meters), `app/services/invoicing.py` (the run), `app/handlers/usage.py` (scheduler, job,
`order.paid` subscriber). Schema: migration 0008.

## Ingestion

`POST /usage/events {meter_key, quantity, occurred_at?, idempotency_key}`, or up to 500 at
once on `/usage/events/batch`.

- **Idempotent on the client's key.** `UNIQUE (user_id, idempotency_key)` is the guarantee;
  the insert is `ON CONFLICT DO NOTHING`. A repeat of a stored event returns it with `200`
  instead of `201`. The same key with a different meter, quantity or `occurred_at` is a client
  bug, and silently keeping either version would bill the wrong amount, so it is `409
  idempotency_key_conflict`. A retry that leaves out `occurred_at` (so the server picked
  "now" the first time) still matches: only an explicit, different time conflicts.
- **Two identical requests at the same moment**: one INSERT wins; the other waits on the
  unique index, inserts nothing, reads the committed row and answers as a duplicate. Tested
  with real parallel connections (`tests/concurrency/test_usage_ingestion_concurrency.py`).
- **The ingestion window** is 5 minutes into the future (clock skew between the customer's
  servers and ours) and 35 days into the past (a month plus slack for a client that buffered
  events through an outage). Anything older would be past every invoice run that could
  still bill it on time, and would usually be a bug (a timestamp in seconds read as ms).
- **Batches** are per-event: each event is created, a duplicate, or rejected with the error
  the single endpoint would give, and a bad event doesn't fail the good ones. That matches
  how metering clients work: they flush a buffer and drop or retry individual failures. One
  INSERT for the whole batch keeps a 500-event flush to a handful of statements.

There is no request hash column on `usage_events`, so "same payload" is decided by comparing
the stored columns. That is all an event has, so nothing is lost.

## Aggregation

A meter aggregates its events for the period in one of three ways (in SQL: `sum`, `max` and
`count(*)` per meter, then `domain.tiers.billable_quantity` picks one):

| Aggregation | Billable quantity | Typical meter |
|---|---|---|
| `sum` | total of the quantities | API calls, GB transferred, build minutes |
| `max` | the largest single report | peak seats, peak storage (the client reports a gauge) |
| `count` | number of events, ignoring quantity | builds, deploys, documents processed |

`max` is "peak reported value", not a time-weighted average: averages need a sampling
contract with the client (report every hour, carry the last value forward) that a simple
event API can't enforce, and "you pay for your peak" is easy to explain on an invoice.

## Graduated tiers

`amount = sum over tiers of (units falling in the tier) x unit_cents`, tiers sorted by
`up_to` with `null` as infinity. Graduated rather than volume pricing because a volume price
(every unit at the rate of the tier the total lands in) makes the bill drop when usage
crosses into a cheaper tier, which customers notice and game. With graduated tiers one more
unit never lowers the bill. Validation: at least one tier, `up_to` positive and strictly
ascending, exactly one open-ended tier (so every quantity has a price), `unit_cents` a
non-negative integer. `unit_cents` is whole cents: sub-cent unit prices (e.g. $0.0004 per
call) would need a "per N units" field the schema doesn't have; price per thousand calls by
choosing the unit instead ("1k calls").

The invoice line stores the per-tier breakdown (`tier_detail`) next to the quantity and the
amount, so an invoice explains itself even after the meter's tiers change.

## The invoice run

Hourly, `invoice_scheduler` enqueues `invoice_run` for the previous month with
`dedupe_key = "invoice-run:YYYY-MM"`: whatever the number of workers and ticks, the job
exists once per month. Admins can also `POST /admin/invoices/run {period}` for a month that
is over (`422 period_not_over` otherwise); it runs the same code and is just as safe to
repeat.

Per customer with unbilled events before the end of the period, **one transaction**:

1. `INSERT INTO invoices ... ON CONFLICT (user_id, period_start, period_end) DO NOTHING`, then
   `SELECT ... FOR UPDATE`. A finalized invoice means this customer was already billed for
   the period: stop. A concurrent run blocks on the unique index until the first commits,
   then sees the finalized invoice and stops.
2. Attach events: `UPDATE usage_events SET invoice_id = :invoice WHERE user_id = :user AND
   invoice_id IS NULL AND occurred_at < :period_end`. `invoice_id IS NULL` is what makes an
   event billable exactly once, whatever else is running.
3. Aggregate per meter, price with the meter's tiers, insert `invoice_lines`.
4. Subtotal 0: the invoice is `paid` with no order and no charge.
5. Otherwise an order (`kind = 'invoice'`) with one item per line (`price_kind 'usage'`,
   quantity 1 at the line amount, the meter's product, a name like `Acme API: API calls
   (12345 call)`), tax from `app.services.tax.quote_tax` with the customer's latest billing
   address, linked from the invoice, which becomes `open`. COMMIT.

Then, outside any transaction, charge the order with the default saved card,
`idempotency_key = "order:<order_id>:charge"`, and record the result in a second
transaction: payments row, `payment.succeeded`, `fulfilment.mark_order_paid` (which emits
`order.paid`; our subscriber marks the invoice `paid`, whichever path paid the order, the
run or a later webhook). A decline or no saved card leaves the invoice `open` (still owed),
fails the order and emails the customer (`invoice_payment_failed`, once per invoice and
reason).

### Why invoices are idempotent, and why it matters most here

A usage invoice is assembled by our code from thousands of rows at a time nobody is
watching, then charged without the customer present. A duplicate is not a duplicate
"order" a customer can spot and cancel: it is a second charge on a card for the same month.
So the run is built so that being run twice is the normal case, not an incident:

- **One invoice per customer per period** is a `UNIQUE` constraint, not a check in code.
- **Each event belongs to at most one invoice**: the conditional `UPDATE ... WHERE invoice_id
  IS NULL` claims it.
- **One charge per invoice**: the provider idempotency key is derived from our order id, so
  any retry (a rerun, a job retried after its lease ran out, a crash between the charge and
  recording it) gets the original charge back. The run only charges invoices whose order has
  no payment attempt yet, and a per-invoice advisory lock (on its own connection, never a row
  lock held across the network call) keeps two runners from calling the provider for the
  same invoice at once.
- **Recording is idempotent**: `payments` is unique per provider payment id and
  `mark_order_paid` ignores an order that is already paid.

Tests: the run executed twice creates one invoice and charges once (`FakeProvider.count
("charge") == 1`); two runs at the same moment on real connections; a crash after the charge
and before recording replays the same charge; a provider error leaves the invoice for the
next run.

## Late events

An event can arrive after its month was invoiced (a buffered client, a retry): it is still
inside the 35-day window, but its period's invoice is final. It is **billed in the next
run**: step 2 attaches every unbilled event with `occurred_at` before the end of the period
being run, not only events inside it. We never reopen a finalized invoice: it may already be
paid, and amending a charged invoice means a second charge the customer didn't expect.

Consequences, accepted:
- For `sum` and `count` meters the total billed over time is exact; the late units just show
  up a month later (the invoice's events keep their real `occurred_at`).
- For `max` meters a late report is compared with the next month's peak rather than its own
  month's. A gauge reported late is rare, and recomputing a closed month's peak would mean
  billing a correction line, which we don't have.
- `GET /account/usage` counts the same events the next invoice will (this month's plus unbilled
  late ones), so the estimate matches the invoice.

## Small amounts

A total between 1 cent and the card minimum (50 cents) can't be charged. Rather than leave an
uncollectable open invoice, the customer's transaction is rolled back: no invoice, the events
stay unbilled and roll into the next month's run. A customer who stops using the product with
30 cents of usage is never billed for it, which is cheaper than the card fee would have been.

## Known gaps (follow-ups)

- No retry schedule for declined invoices (dunning). A declined invoice keeps its failed
  payment and is not charged again by later runs; one with no saved card is retried by every
  run, so adding a card and rerunning collects it. A "pay this invoice" endpoint or a retry on
  card update belongs with the payment-methods work.
- Tiers and aggregation in effect **at run time** price all unbilled events. Changing a meter's
  price mid-month reprices the whole month. Versioned tiers would need a schema change.
- `void` and `uncollectible` statuses exist in the schema but nothing sets them yet.
