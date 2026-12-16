import http from 'k6/http';
import { check } from 'k6';
import { Counter } from 'k6/metrics';
import {
  adminEmail,
  api,
  clearCart,
  createRunCoupon,
  createRunProduct,
  envInt,
  jsonHeaders,
  loadPassword,
  loadUsersCount,
  loginToken,
  parseJson,
  setupIp,
  shippingAddress,
  uniqueRunId,
  userEmail,
} from '../lib.js';

const raceUsers = envInt('RACE_USERS', 10);
const seededUsers = loadUsersCount();

if (raceUsers > seededUsers) {
  throw new Error(
    `RACE_USERS (${raceUsers}) must be <= LOAD_USERS (${seededUsers}); re-run the seed script`,
  );
}

const raceSuccess = new Counter('race_success');
const raceConflict = new Counter('race_conflict');
const raceUnexpected = new Counter('race_unexpected');

export const options = {
  scenarios: {
    checkout_race: {
      executor: 'per-vu-iterations',
      vus: raceUsers,
      iterations: 1,
      maxDuration: '30s',
      gracefulStop: '10s',
    },
  },
  thresholds: {
    checks: ['rate>0.99'],
    race_success: ['count==1'],
    race_conflict: [`count==${raceUsers - 1}`],
    race_unexpected: ['count==0'],
  },
};

export function setup() {
  const run = uniqueRunId();
  const adminToken = loginToken(adminEmail(), loadPassword(), setupIp(900, run));
  const product = createRunProduct(adminToken, {
    name: `Load Race Product ${run}`,
    sku: `LOAD-RACE-${run}`,
    price: '25.00',
    stock: 1,
  });
  const coupon = createRunCoupon(adminToken, {
    code: `RACE-${run}`.toUpperCase(),
    type: 'fixed',
    value: '5.00',
    maxUses: 1,
  });

  const users = [];
  for (let i = 0; i < raceUsers; i += 1) {
    const ip = setupIp(i + 1, run);
    const token = loginToken(userEmail(i), loadPassword(), ip);
    clearCart(token, ip);
    const cartResponse = http.post(
      api('/cart/items'),
      JSON.stringify({ product_id: product.id, quantity: 1 }),
      { headers: jsonHeaders(token), tags: { name: 'POST /api/v1/cart/items' } },
    );
    if (cartResponse.status !== 201) {
      throw new Error(`Cart setup failed for user ${i}: ${cartResponse.status} ${cartResponse.body}`);
    }
    users.push({ token });
  }

  return { run, adminToken, product, coupon, users };
}

export default function (data) {
  const user = data.users[(__VU - 1) % data.users.length];
  const response = http.post(
    api('/orders'),
    JSON.stringify({
      shipping_address: shippingAddress(),
      coupon_code: data.coupon.code,
    }),
    { headers: jsonHeaders(user.token), tags: { name: 'POST /api/v1/orders' } },
  );
  const body = parseJson(response) || {};
  const conflict =
    (response.status === 409 && body.code === 'INSUFFICIENT_STOCK') ||
    (response.status === 422 && body.code === 'COUPON_EXHAUSTED');

  if (response.status === 201) {
    raceSuccess.add(1);
  } else if (conflict) {
    raceConflict.add(1);
  } else {
    raceUnexpected.add(1);
    console.error(
      `unexpected race response: status=${response.status} body=${response.body}`,
    );
  }

  check(response, {
    'race response is one winner or expected conflict': (r) =>
      r.status === 201 || conflict,
    'race never returns 5xx': (r) => r.status < 500,
  });
}

export function teardown(data) {
  const productResponse = http.get(api(`/products/${data.product.slug}`), {
    headers: jsonHeaders(null),
    tags: { name: 'GET /api/v1/products/:slug' },
  });
  check(productResponse, {
    'race left no stock': (r) => r.status === 200 && r.json('stock') === 0,
  });

  const couponsResponse = http.get(api('/admin/coupons?limit=100'), {
    headers: jsonHeaders(data.adminToken),
    tags: { name: 'GET /api/v1/admin/coupons' },
  });
  const coupons = couponsResponse.status === 200 ? couponsResponse.json('items') : [];
  const stored = coupons.find((item) => item.id === data.coupon.id);
  check(couponsResponse, {
    'race consumed coupon exactly once': () =>
      Boolean(stored) && stored.uses === 1 && stored.max_uses === 1,
  });
  if (stored) {
    console.log(
      `run=${data.run} final_stock=${productResponse.json('stock')} coupon_uses=${stored.uses}`,
    );
  }
}
