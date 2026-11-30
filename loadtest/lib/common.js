// Shared helpers for the Storefront k6 scripts. Plain k6 modules, no npm.
import http from 'k6/http';
import { check, fail } from 'k6';
import exec from 'k6/execution';

export const BASE_URL = (__ENV.BASE_URL || 'http://localhost:8000').replace(/\/$/, '');
export const API = `${BASE_URL}/api/v1`;
// The run tag scripts/load_test_data.py printed ("run abc123"): customers are
// load<RUN>.<n>@example.test, the admin is load<RUN>@admin.load.test.
export const RUN = __ENV.RUN || '';
export const CUSTOMERS = parseInt(__ENV.CUSTOMERS || '100000', 10);
export const PASSWORD = __ENV.PASSWORD || 'load-test-password';

// Every VU looks like its own client IP (the API must run with TRUST_PROXY=true), so the
// per-IP rate limits on login apply per simulated user instead of to the whole test.
export function clientIp() {
  const vu = exec.vu.idInTest;
  return `10.${(vu >> 16) & 255}.${(vu >> 8) & 255}.${vu & 255}`;
}

export function headers(extra = {}) {
  return {
    'Content-Type': 'application/json',
    'X-Requested-With': 'k6',
    'X-Forwarded-For': clientIp(),
    ...extra,
  };
}

export function getJson(url, tags) {
  const res = http.get(url, { headers: headers(), tags });
  check(res, { [`${tags.name} 200`]: (r) => r.status === 200 });
  return res.status === 200 ? res.json() : null;
}

export function postJson(url, body, tags, extraHeaders = {}) {
  return http.post(url, JSON.stringify(body), { headers: headers(extraHeaders), tags });
}

// Signs in once per VU; k6 keeps the session cookie in the VU's cookie jar as long as the
// script sets options.noCookiesReset (k6 otherwise clears the jar before every iteration).
export function login(email) {
  const res = postJson(`${API}/auth/login`, { email, password: PASSWORD }, { name: 'login' });
  if (!check(res, { 'login 200': (r) => r.status === 200 })) {
    fail(`login failed for ${email}: ${res.status} ${res.body}`);
  }
}

export function customerEmail() {
  if (!RUN) fail('set RUN to the run tag printed by scripts/load_test_data.py');
  const n = 1 + ((exec.vu.idInTest * 7919) % CUSTOMERS);
  return `load${RUN}.${n}@example.test`;
}

export function adminEmail() {
  if (!RUN) fail('set RUN to the run tag printed by scripts/load_test_data.py');
  return `load${RUN}@admin.load.test`;
}

export function uuid() {
  // Good enough for idempotency keys in a load test.
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
  });
}
