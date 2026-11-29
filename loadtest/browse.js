// Anonymous catalog browsing: categories, product pages by category, search, product detail.
//   k6 run loadtest/browse.js                       (BASE_URL defaults to http://localhost:8000)
import { sleep } from 'k6';
import { API, getJson } from './lib/common.js';

const SEARCHES = ['pixel', 'studio', 'code kit', 'vault pro', 'lens', 'quill suite', 'forge', 'sonic'];

export const options = {
  scenarios: {
    browse: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        { duration: '30s', target: 50 },
        { duration: '2m', target: 50 },
        { duration: '15s', target: 0 },
      ],
    },
  },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    'http_req_duration{name:categories}': ['p(95)<100'],
    'http_req_duration{name:products}': ['p(95)<150'],
    'http_req_duration{name:search}': ['p(95)<250'],
    'http_req_duration{name:product}': ['p(95)<100'],
    checks: ['rate>0.99'],
  },
};

export default function () {
  const categories = getJson(`${API}/catalog/categories`, { name: 'categories' }) || [];
  if (categories.length) {
    const category = categories[Math.floor(Math.random() * categories.length)];
    let after = '';
    // Page through a category the way a shopper scrolls: one to three pages.
    for (let page = 0; page < 1 + Math.floor(Math.random() * 3); page++) {
      const url = `${API}/catalog/products?category=${category.slug}&limit=24${after ? `&after=${after}` : ''}`;
      const body = getJson(url, { name: 'products' });
      if (!body || !body.items.length) break;
      const product = body.items[Math.floor(Math.random() * body.items.length)];
      getJson(`${API}/catalog/products/${product.slug}`, { name: 'product' });
      if (!body.next_cursor) break;
      after = body.next_cursor;
      sleep(0.5 + Math.random());
    }
  }
  const q = SEARCHES[Math.floor(Math.random() * SEARCHES.length)];
  getJson(`${API}/catalog/products?q=${encodeURIComponent(q)}&limit=24`, { name: 'search' });
  sleep(1 + Math.random() * 2);
}
