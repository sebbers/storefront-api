# 0002: Experiment results use a two-proportion z-test, computed in Python

**Decision:** `GET /admin/experiments/{id}/results` counts in SQL and does the statistics in
plain Python (`app/domain/experiments.py`, no scipy). Each variant is compared with the
control (the first variant) by a two-sided two-proportion z-test on conversion rate, and a
95% confidence interval for the difference in rates.

## What is measured

- **Visitor:** one row in `experiment_assignments`, written on the visitor's FIRST request
  for their variant while the experiment runs. Assignment is `SHA-256(key:visitor_id) mod
  sum(weights)` walked over the cumulative weights, so it is stable without the row; the row
  records exposure. A visitor already recorded keeps the stored variant.
- **Who sets the visitor id:** the frontend. Its Next.js middleware sets the `sf_vid` cookie
  before any API call (format and attributes in `app/api/events.py`) and adds it to the
  request it forwards. The API mints one only as a fallback: it sets it on the response,
  logs `analytics.visitor_cookie_missing` and answers `visitor_minted: true`. See
  "Exposure changes (stage 2)" below for why.
- **Conversion:** the visitor has an `order_paid` event at or after `assigned_at` and before
  `stopped_at`, matched by visitor id or by the user the visitor was linked to on login.
  Each order is credited to a single exposure (see Identity below), and a visitor converts
  at most once, however many orders they place.
- **Revenue per visitor:** the sum of those orders' `total_cents` over all visitors in the
  variant (non-buyers count as zero), in whole cents, rounded half-up with integer arithmetic.

## Exposure changes (stage 2)

Stage 1 recorded nothing on a request without the `sf_vid` cookie and counted the visitor on
their next request. Two problems came out of the review:

1. **It biased the comparison.** Only visitors who made a second request were counted, and
   making a second request happens after seeing the variant: a pricing layout that sends
   more people away after one look would also lose those people from its denominator. That
   is selection on a post-treatment outcome; the arms stop being comparable random samples,
   and the bias can go either way. Exposure is now recorded on the first request.
2. **The first page view raced itself.** A cookieless first load fires `/events` and
   `/experiments/{key}/assignment` in parallel; each minted a different id, and the browser
   kept whichever `Set-Cookie` arrived last. The exposure could then belong to an id the
   browser no longer had, and the next assignment call (under the other id) could hash to a
   different variant than the one already shown. The fix is the middleware contract above: the
   id exists before any API call, so every call of the visit carries the same one. A minted id
   now means a crawler, a script, or a frontend regression, which is why it is logged and
   flagged rather than silently accepted.

What this costs: clients that never keep cookies (crawlers, prefetchers, scripts) now add an
exposure per request, each a non-converting visitor. They land in every arm in proportion to
the weights (assignment is a hash of an id they don't choose meaningfully), so they dilute
both rates and shrink the observed difference toward zero, but do not favour an arm. The
per-IP exposure budget (next) bounds how much of this one source can add.

### Spoofing and the exposure budget

A client can send a fresh, well-formed `sf_vid` on every request, and each one is a new
visitor. Two per-IP limits apply to the assignment endpoint (`app/api/experiments.py`):

- 300 calls a minute (429 after), as before;
- per experiment, 30 **new** exposures per IP per 10 minutes. Past that the call still returns
  the visitor's own hash variant, with `recorded: false`, and nothing is written. Visitors
  already recorded, and experiments that are not running, spend nothing. Refusing a new
  exposure does not depend on the variant, so it removes visitors from every arm alike.

Residual risk, accepted for now:

- **Many IPs.** The limits are per IP, so a botnet, rotating proxies or a large IPv6 range can
  still add up to 30 visitors per address per 10 minutes. Those visitors don't convert (an
  `order_paid` needs a real paid order), so the effect is dilution, not a fake winner:
  significance gets harder to reach, and conversion rates read low. Watch for a sudden jump in
  visitors without a matching jump in `page_view` events.
- **Shared IPs.** A large office or carrier NAT can exceed 30 genuinely new visitors in 10
  minutes; the extra ones see their variant but aren't counted (equally in every arm).
- **One process.** The counters live in the API process (`app/ratelimit.py`): with N
  instances the effective budget is N times larger, and a restart resets it.
- **Targeted inflation of one arm** would need choosing ids that hash into that arm. That is
  possible (the hash is public), but such visitors still never convert, so it lowers that
  arm's rate rather than raising it; buying real orders is the only way to push a variant
  up, and that is not cheap.

A stronger fix, if this ever matters: count only visitors that also have a `page_view` event
before the assignment (pre-treatment evidence of a real browser), or sign the visitor id
server-side in the middleware so the API can reject ids it never issued.

## The math

With control `c1` conversions out of `n1` visitors and the variant `c2 / n2`:

```
p1 = c1/n1, p2 = c2/n2, diff = p2 - p1
pooled p   = (c1 + c2) / (n1 + n2)
SE_pooled  = sqrt(p (1 - p) (1/n1 + 1/n2))       # H0: both groups share one rate
z          = diff / SE_pooled
p-value    = 2 (1 - Phi(|z|)) = erfc(|z| / sqrt 2)
SE_unpooled = sqrt(p1 (1 - p1)/n1 + p2 (1 - p2)/n2)
95% CI     = diff +- 1.959964 * SE_unpooled
```

`Phi(x) = (1 + erf(x / sqrt 2)) / 2` from `math.erf`. The p-value uses `math.erfc` directly
because `1 - Phi(z)` rounds to 0 for large `z`. The test uses the pooled error because it
assumes H0; the interval uses the unpooled one because it describes the difference we saw.
When a group is empty or nobody (or everybody) converted, the test is undefined and the API
returns `comparison: null` instead of a division by zero.

Checked against a textbook case (200/1000 vs 250/1000: z = 2.677, p = 0.0074, CI
[0.0135, 0.0865]) and a hand-computed 4-visitor example in the tests.

## Options considered

- **scipy.stats:** correct and short, but a large dependency for two formulas, and the point
  of this code is that the formulas are visible and tested.
- **Statistics in SQL:** Postgres has no `erf`, so the p-value would need an approximation
  in SQL. Counting is what SQL is good at; the stats are a few lines of Python on top.
- **Chi-squared test:** equivalent to the two-sided z-test for a 2x2 table (chi2 = z^2), but
  it gives no direction and no interval for the difference.
- **Bayesian (Beta-Binomial, "probability to beat control"):** easier to explain and less
  fragile under peeking, but it needs a prior and sampling or numerical integration. A
  reasonable next step.

## Results endpoint after the exposure change

Re-checked: `GET /admin/experiments/{id}/results` needed no change. It counts rows in
`experiment_assignments`, and what changed is which visitors get a row (all of them, from
their first request, up to the per-IP budget), not how a row is matched to conversions.
`assigned_at` is now the moment of the first request, which is the moment the variant was
first shown, so the conversion window (at or after `assigned_at`, before `stopped_at`) is
the right one. Results gathered under the stage 1 rule are not comparable with results under
the new rule: an experiment that ran across the deploy mixes both, and should be restarted as a
new experiment rather than read as one.

## Limits (read these before trusting a "significant")

- **Peeking.** The p-value is valid once, at a sample size fixed in advance. Checking the
  results page every day and stopping the first time p < 0.05 inflates the false-positive
  rate far above 5% (with daily looks over a month, to roughly 20-30%). Decide the sample size
  first, or move to a sequential method (alpha spending, mSPRT) before using this to stop
  tests early.
- **Minimum sample size.** The normal approximation needs enough conversions in each group.
  The API flags any variant with fewer than 100 visitors or 10 conversions. That is a floor,
  not a plan: to detect a lift from 5% to 6% (20% relative) with 80% power at alpha = 0.05
  needs about 8,000 visitors per variant (`n ~ (1.96 + 0.84)^2 (p1 q1 + p2 q2) / diff^2`).
- **Multiple variants.** Each non-control variant gets its own test against control, with no
  correction. With a control and two variants and no real effect, the chance either looks
  significant is about 10%, not 5%. Use Bonferroni (alpha / k) when reading more than two.
- **Revenue per visitor has no test.** Revenue is heavy-tailed (one large order dominates);
  a t-test on it would be misleading at this volume. It is reported as a descriptive number.
- **Identity.** A visitor is a cookie. The same person on two devices is two visitors, and
  can be in two variants; logging in links each visitor to the user but does not merge them.
  Both exposures then match that user's orders through `user_id`, so each order is credited to
  exactly one exposure before counting: the exposure with the same visitor id as the order,
  else the user's earliest eligible exposure. Without that rule one order would be a
  conversion in both arms, conversions would exceed buyers, and the arms would stop being
  independent samples, which the z-test assumes. What remains is real, but smaller: the
  person was still shown both variants, and the non-buying device stays in its arm as a
  non-converting visitor, so cross-device users pull both rates down and blur the difference.
  Clearing cookies re-randomizes, with the same effect. Neither is corrected for. A
  browser that drops the cookie between the first request and the next (blocked cookies,
  or a client that broke the middleware contract) also leaves a non-converting exposure
  behind, in whichever arm it hashed to.
- **What counts as a conversion.** Only `checkout` orders write an `order_paid` event.
  Automatic renewals, invoices and 0-cent redemptions are not decisions made on the page under
  test, and counting a renewal as a conversion would add noise to both arms.
- **Attribution window.** Any paid order after assignment counts, for as long as the
  experiment runs. A visitor exposed on day 1 has more time to convert than one exposed on the
  last day; that is the same for every variant, so it biases rates down but not the
  comparison.
- **No restart.** A stopped experiment cannot be started again, and variants are frozen once
  it starts: changing weights mid-run would move visitors between buckets and mix two
  experiments into one result. Create a new experiment instead.
