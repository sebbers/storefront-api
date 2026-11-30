# 0008: Comp subscriptions end quietly at their period end unless the customer added a card

Status: accepted (backend hardening, stage 3)

## Context

A subscription can start without a card. A redeem code (`app/services/redemptions.py`) or an
admin grant (`app/services/admin_ops.py`) creates a $0 `redemption` order, and its `order.paid`
starts the subscription like any checkout. We call these **comp** subscriptions: the customer
got a period for free and was never asked for a card.

Before this decision, the renewal engine treated a comp like any paid subscription. At the
period end it found no card, recorded `payment_failed:no_payment_method`, moved the subscription
to `past_due`, emailed "Add a card to keep …" three times over five days, and then canceled it
as `retries_exhausted` with a "we couldn't collect the renewal payment" email. That is the
dunning flow for a customer whose payment failed. For someone who got a free month and never
agreed to pay, it reads as a billing problem they don't have, and four emails is too many.

## Decision

At the period end, the renewal job (`renewals._prepare`, step 1, under the subscription lock)
checks whether the subscription is a comp **and** whether the customer added or chose a card
for it since it started (`subscriptions.comp_card`):

- **Comp with no card the customer added** (no card at all, or only cards saved before the
  comp started): the subscription ends quietly. It goes to `canceled` through the `period_ended_canceled` transition with
  reason `comp_ended`. `ended_at` is the period end, so the customer keeps the whole comp
  period. No renewal order is created (a pending one from an earlier crashed run is
  canceled). There is no dunning email and no `subscription_canceled` email. One `comp_ended`
  email goes out instead, saying the free access ended, nothing was charged, and they can
  subscribe at any time (price per interval, link to the catalog). The change is audited
  (`subscription.canceled`, reason `comp_ended`) like every other end.
- **Comp with a card the customer added** (saved after the comp started, or picked for this
  subscription with "change card"): it renews normally on that card. The renewal is charged
  off-session, and if that charge fails, the usual dunning applies. Adding a card is the
  customer's consent to be charged.

### Which card counts

A comp starts like any subscription, so its `payment_method_id` is the user's default card at
that moment, if they had one: a card saved for an unrelated earlier purchase. That card is
**not** consent to pay for the comp. The customer never agreed to pay for this product, and
charging it at the period end would be a surprise charge. So a comp renews only on:

1. the subscription's own card, if the customer chose it for this subscription
   (`subscription.payment_method_changed` in the audit log for this subscription and card), or
2. otherwise, a live card saved after the subscription started (`payment_methods.created_at >
   subscriptions.created_at`), the default first, then the newest.

Anything else is "no card" for a comp. A card that was removed and added back keeps its
original `created_at`, so re-adding an old card doesn't count by itself. Picking it for the
subscription does.

The `trial_ending` notice ("your card will be charged on …") is not sent for a comp that will
end at its trial end. It still goes out to a comp that will renew on a card the customer added.

### What counts as a comp

`subscriptions_repo.is_comp`: the subscription's `started` event points at a `redemption`
order, **and** no renewal order with a non-zero total has been paid for it since. Once a comp
has been renewed by a real charge, it is a paid subscription. If its card disappears later, it
goes through dunning like any other paid subscription.

A subscription with no `started` history (created by hand, or migrated) is not a comp. It gets
dunning and is never ended silently. That is the safer default for revenue.

A comp whose next charge would be $0 (a 100% discount that never ends) is not ended: there
is nothing to charge, so it renews as usual.

A comp set to `cancel_at_period_end` ends with the reason the customer asked for
(`canceled_at_period_end`), not `comp_ended`.

## Consequences

- Comp customers without a card never see a dunning email or a past-due state.
- The ending is final (`canceled` is terminal). A comp customer who comes back later
  subscribes again through checkout, which makes a new subscription. There is no "grace"
  window to add a card after the period end. To keep the comp, they add a card before the
  period ends.
- Admin reports that count `canceled` subscriptions by reason can tell comp endings apart
  from involuntary churn (`retries_exhausted`).

## Open questions

- A comp that will end gets no notice before its period end, only the `comp_ended` email
  afterwards. A reminder a few days before ("your free access ends on …, add a card to
  continue") would need a new email template and a scheduler pass.
- The `comp_ended` email links to `<app_url>/products`. If the frontend uses a different
  catalog route, the link should change with it.
