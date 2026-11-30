// The admin order search: number prefix, customer email, customer name, with status and date
// filters, newest first. This is the trigram (pg_trgm) query the performance doc explains.
//
//   RUN=<tag> k6 run loadtest/admin_search.js
import { sleep } from 'k6';
import { API, adminEmail, getJson, login, RUN } from './lib/common.js';

const NAMES = ['hopper', 'lovelace', 'torvalds', 'liskov', 'turing', 'grace', 'ada', 'ritchie'];
const STATUSES = ['', '', '', 'paid', 'refunded', 'failed'];

export const options = {
  // k6 clears each VU's cookie jar between iterations by default; keep the session from login().
  noCookiesReset: true,
  scenarios: {
    admins: { executor: 'constant-vus', vus: 5, duration: '2m' },
  },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    'http_req_duration{name:admin_orders_search}': ['p(95)<300'],
    'http_req_duration{name:admin_orders_recent}': ['p(95)<150'],
    'http_req_duration{name:admin_metrics}': ['p(95)<1500'],
    checks: ['rate>0.99'],
  },
};

let signedIn = false;

function term() {
  const r = Math.random();
  if (r < 0.4) return `LT${RUN}-${Math.floor(Math.random() * 99999)}`; // an order number
  if (r < 0.7) return `load${RUN}.${1 + Math.floor(Math.random() * 99999)}@`; // an email
  return NAMES[Math.floor(Math.random() * NAMES.length)]; // a name
}

export default function () {
  if (!signedIn) {
    login(adminEmail());
    signedIn = true;
  }
  getJson(`${API}/admin/orders?limit=50`, { name: 'admin_orders_recent' });
  const status = STATUSES[Math.floor(Math.random() * STATUSES.length)];
  const q = encodeURIComponent(term());
  getJson(`${API}/admin/orders?q=${q}${status ? `&status=${status}` : ''}&limit=50`, { name: 'admin_orders_search' });
  if (Math.random() < 0.1) {
    getJson(`${API}/admin/metrics`, { name: 'admin_metrics' });
  }
  sleep(1 + Math.random() * 2);
}
