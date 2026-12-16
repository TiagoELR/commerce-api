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
  setupIp,
  shippingAddress,
  uniqueRunId,
  userEmail,
} from '../lib.js';

const vus = envInt('VUS', 8);
const duration = __ENV.DURATION || '15s';
const initialStock = envInt('INITIAL_STOCK', 20000);
const seededUsers = loadUsersCount();

if (vus > seededUsers) {
  throw new Error(`VUS (${vus}) must be <= LOAD_USERS (${seededUsers}); re-run the seed script`);
}

const ordersCreated = new Counter('checkout_orders_created');
const orderFailures = new Counter('checkout_order_failures');

export const options = {
  scenarios: {
    checkout_hot: {
      executor: 'constant-vus',
      vus,
      duration,
      gracefulStop: '10s',
    },
  },
  thresholds: {
    checks: ['rate>0.99'],
    http_req_failed: ['rate<0.01'],
    checkout_orders_created: ['count>0'],
    checkout_order_failures: ['count==0'],
    'http_req_duration{name:POST /api/v1/orders}': ['p(95)<1500', 'p(99)<3000'],
  },
};

export function setup() {
  const run = uniqueRunId();
  const adminToken = loginToken(adminEmail(), loadPassword(), setupIp(900, run));
  const product = createRunProduct(adminToken, {
    name: `Load Hot Product ${run}`,
    sku: `LOAD-HOT-${run}`,
    price: '10.00',
    stock: initialStock,
  });
  const coupon = createRunCoupon(adminToken, {
    code: `HOT-${run}`.toUpperCase(),
    type: 'fixed',
    value: '1.00',
    maxUses: initialStock,
  });

  const tokens = [];
  for (let i = 0; i < vus; i += 1) {
    const ip = setupIp(i + 1, run);
    const token = loginToken(userEmail(i), loadPassword(), ip);
    clearCart(token, ip);
    tokens.push(token);
  }

  return {
    run,
    adminToken,
    product,
    coupon,
    tokens,
  };
}

export default function (data) {
  const token = data.tokens[(__VU - 1) % data.tokens.length];
  const headers = jsonHeaders(token);
  const addResponse = http.post(
    api('/cart/items'),
    JSON.stringify({ product_id: data.product.id, quantity: 1 }),
    { headers, tags: { name: 'POST /api/v1/cart/items' } },
  );
  const cartOk = check(addResponse, {
    'cart item added': (r) => r.status === 201,
  });
  if (!cartOk) {
    console.error(`cart add failed: ${addResponse.status} ${addResponse.body}`);
    return;
  }

  const orderResponse = http.post(
    api('/orders'),
    JSON.stringify({
      shipping_address: shippingAddress(),
      coupon_code: data.coupon.code,
    }),
    { headers, tags: { name: 'POST /api/v1/orders' } },
  );
  const orderOk = check(orderResponse, {
    'checkout returns 201': (r) => r.status === 201,
    'coupon applied server-side': (r) => r.status === 201 && r.json('total') === '9.00',
  });
  if (orderOk) {
    ordersCreated.add(1);
  } else {
    orderFailures.add(1);
    console.error(`checkout failed: ${orderResponse.status} ${orderResponse.body}`);
  }
}

export function teardown(data) {
  const productResponse = http.get(api(`/products/${data.product.slug}`), {
    headers: jsonHeaders(null),
    tags: { name: 'GET /api/v1/products/:slug' },
  });
  check(productResponse, {
    'product still readable after load': (r) => r.status === 200,
    'stock never goes negative': (r) => r.status === 200 && r.json('stock') >= 0,
    'stock was decremented': (r) => r.status === 200 && r.json('stock') < initialStock,
  });

  const couponsResponse = http.get(api('/admin/coupons?limit=100'), {
    headers: jsonHeaders(data.adminToken),
    tags: { name: 'GET /api/v1/admin/coupons' },
  });
  const coupons = couponsResponse.status === 200 ? couponsResponse.json('items') : [];
  const stored = coupons.find((item) => item.id === data.coupon.id);
  check(couponsResponse, {
    'coupon found after load': () => Boolean(stored),
    'coupon uses match max_uses bound': () => Boolean(stored) && stored.uses >= 1,
    'coupon uses never exceed max_uses': () =>
      Boolean(stored) && stored.uses <= stored.max_uses,
  });
  if (stored) {
    console.log(
      `run=${data.run} final_stock=${productResponse.json('stock')} coupon_uses=${stored.uses}`,
    );
  }
}
