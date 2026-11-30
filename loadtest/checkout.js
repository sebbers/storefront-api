// Signed-in customers: add to cart, quote, checkout against the fake payment provider, then
// deliver the provider's signed payment_intent.succeeded webhook and poll until the worker has
// marked the order paid.
//
//   RUN=<tag> FAKE_WEBHOOK_SECRET=whsec_fake_dev_secret k6 run loadtest/checkout.js
//
// Needs: the API with PAYMENT_PROVIDER=fake and TRUST_PROXY=true, and a worker running
// (python -m app.jobs.worker) so webhooks are processed.
import http from 'k6/http';
import crypto from 'k6/crypto';
import { check, sleep } from 'k6';
import { Counter, Trend } from 'k6/metrics';
import { API, customerEmail, getJson, headers, login, postJson, uuid } from './lib/common.js';

const WEBHOOK_SECRET = __ENV.FAKE_WEBHOOK_SECRET || 'whsec_fake_dev_secret';
const ADDRESS = { line1: '1 Load St', city: 'Springfield', region: 'CA', postal_code: '94000', country: 'US' };

const timeToPaid = new Trend('time_to_paid', true);
const notPaid = new Counter('orders_not_paid');

export const options = {
  // k6 clears each VU's cookie jar between iterations by default; keep the session from login().
  noCookiesReset: true,
  scenarios: {
    buyers: {
      executor: 'constant-arrival-rate',
      rate: 5, // checkouts per second
      timeUnit: '1s',
      duration: '2m',
      preAllocatedVUs: 20,
      maxVUs: 60,
    },
  },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    'http_req_duration{name:add_to_cart}': ['p(95)<200'],
    'http_req_duration{name:quote}': ['p(95)<250'],
    'http_req_duration{name:checkout}': ['p(95)<500'],
    'http_req_duration{name:webhook}': ['p(95)<150'],
    time_to_paid: ['p(95)<5000'], // webhook received -> worker marked the order paid
    orders_not_paid: ['count<1'],
    checks: ['rate>0.99'],
  },
};

let signedIn = false;
let priceIds = [];

function sign(body) {
  const ts = Math.floor(Date.now() / 1000);
  const mac = crypto.hmac('sha256', WEBHOOK_SECRET, `${ts}.${body}`, 'hex');
  return `t=${ts},v1=${mac}`;
}

export default function () {
  if (!signedIn) {
    login(customerEmail());
    const page = getJson(`${API}/catalog/products?limit=100`, { name: 'products' });
    priceIds = page.items.flatMap((p) => p.prices.filter((pr) => pr.kind === 'one_time').map((pr) => pr.id));
    signedIn = true;
  }
  const priceId = priceIds[Math.floor(Math.random() * priceIds.length)];
  const added = postJson(`${API}/cart/items`, { price_id: priceId, quantity: 1 }, { name: 'add_to_cart' });
  check(added, { 'add_to_cart 200': (r) => r.status === 200 });

  const quote = postJson(`${API}/checkout/quote`, { billing_address: ADDRESS }, { name: 'quote' });
  check(quote, { 'quote 200': (r) => r.status === 200 });

  const key = `k6-${uuid()}`;
  const res = postJson(`${API}/checkout`, { billing_address: ADDRESS }, { name: 'checkout' }, { 'Idempotency-Key': key });
  if (!check(res, { 'checkout 201': (r) => r.status === 201 })) return;
  const order = res.json();
  if (!order.client_secret) return; // a $0 order is paid at once

  // The fake provider's client secret is "<intent id>_secret".
  const intentId = order.client_secret.replace(/_secret$/, '');
  const event = JSON.stringify({
    id: `evt_k6_${uuid()}`,
    type: 'payment_intent.succeeded',
    created: Math.floor(Date.now() / 1000),
    data: { object: { id: intentId, object: 'payment_intent', amount: order.total_cents, amount_received: order.total_cents, currency: 'usd' } },
  });
  const sent = Date.now();
  const hook = http.post(`${API}/webhooks/stripe`, event, {
    headers: { 'Content-Type': 'application/json', 'Stripe-Signature': sign(event) },
    tags: { name: 'webhook' },
  });
  check(hook, { 'webhook 200': (r) => r.status === 200 });

  for (let i = 0; i < 40; i++) {
    const status = http.get(`${API}/checkout/orders/${order.order_number}`, { headers: headers(), tags: { name: 'poll_order' } });
    if (status.status === 200 && status.json().status === 'paid') {
      timeToPaid.add(Date.now() - sent);
      return;
    }
    sleep(0.25);
  }
  notPaid.add(1);
}
