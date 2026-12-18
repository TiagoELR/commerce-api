import http from 'k6/http';
import { check, sleep } from 'k6';
import { api, baseUrl, clientIp, envInt, jsonHeaders } from '../lib.js';

const vus = envInt('VUS', 2);
const duration = __ENV.DURATION || '15s';

export const options = {
  scenarios: {
    smoke: {
      executor: 'constant-vus',
      vus,
      duration,
      gracefulStop: '10s',
    },
  },
  thresholds: {
    checks: ['rate>0.99'],
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<500', 'p(99)<1000'],
  },
};

function get(path, ip) {
  return http.get(`${baseUrl()}${path}`, {
    headers: jsonHeaders(null, ip),
    tags: { name: `GET ${path}` },
  });
}

export default function () {
  const ip = clientIp(__VU, __ITER, '198.20');
  const live = get('/health/live', ip);
  const ready = get('/health/ready', ip);
  const categories = get(api('/categories'), ip);
  const products = get(api('/products?limit=20'), ip);

  check(live, { 'live returns 200': (r) => r.status === 200 });
  check(ready, { 'ready returns 200': (r) => r.status === 200 });
  check(categories, { 'categories returns 200': (r) => r.status === 200 });
  check(products, {
    'products returns 200': (r) => r.status === 200,
    'products payload has items': (r) => r.status === 200 && Array.isArray(r.json('items')),
  });
  sleep(1);
}
