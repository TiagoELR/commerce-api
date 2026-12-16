import http from 'k6/http';
import { check } from 'k6';
import { Counter } from 'k6/metrics';
import crypto from 'k6/crypto';
import {
  adminEmail,
  api,
  clearCart,
  createRunProduct,
  envInt,
  jsonHeaders,
  loadPassword,
  loginToken,
  setupIp,
  shippingAddress,
  uniqueRunId,
  userEmail,
} from '../lib.js';

const vus = envInt('VUS', 20);
const secret = __ENV.WEBHOOK_SECRET;

if (!secret) {
  throw new Error('WEBHOOK_SECRET is required (same PAYMENT_WEBHOOK_SECRET as the API)');
}
if (vus < 2) {
  throw new Error('VUS must be >= 2 to exercise duplicate webhook concurrency');
}

const webhookProcessed = new Counter('webhook_processed');
const webhookDuplicate = new Counter('webhook_duplicate');
const webhookUnexpected = new Counter('webhook_unexpected');

export const options = {
  scenarios: {
    webhooks_concurrent: {
      executor: 'per-vu-iterations',
      vus,
      iterations: 1,
      maxDuration: '30s',
      gracefulStop: '10s',
    },
  },
  thresholds: {
    checks: ['rate>0.99'],
    webhook_processed: ['count==1'],
    webhook_duplicate: [`count==${vus - 1}`],
    webhook_unexpected: ['count==0'],
  },
};

export function setup() {
  const run = uniqueRunId();
  const adminToken = loginToken(adminEmail(), loadPassword(), setupIp(900, run));
  const product = createRunProduct(adminToken, {
    name: `Load Webhook Product ${run}`,
    sku: `LOAD-WH-${run}`,
    price: '30.00',
    stock: 2,
  });

  const customerIp = setupIp(1, run);
  const customerToken = loginToken(userEmail(0), loadPassword(), customerIp);
  clearCart(customerToken, customerIp);
  const cartResponse = http.post(
    api('/cart/items'),
    JSON.stringify({ product_id: product.id, quantity: 1 }),
    { headers: jsonHeaders(customerToken), tags: { name: 'POST /api/v1/cart/items' } },
  );
  if (cartResponse.status !== 201) {
    throw new Error(`Cart setup failed: ${cartResponse.status} ${cartResponse.body}`);
  }

  const orderResponse = http.post(
    api('/orders'),
    JSON.stringify({ shipping_address: shippingAddress() }),
    { headers: jsonHeaders(customerToken), tags: { name: 'POST /api/v1/orders' } },
  );
  if (orderResponse.status !== 201) {
    throw new Error(`Order setup failed: ${orderResponse.status} ${orderResponse.body}`);
  }
  const order = orderResponse.json();

  const event = {
    id: `evt_load_${run}`,
    type: 'payment.succeeded',
    data: { reference: order.payment_reference, amount: order.total },
  };
  const payload = JSON.stringify(event);
  const signature = crypto.hmac('sha256', secret, payload, 'hex');

  return {
    run,
    payload,
    signature,
    orderId: order.id,
    customerToken,
    productSlug: product.slug,
  };
}

export default function (data) {
  const response = http.post(
    api('/webhooks/payments/fake'),
    data.payload,
    {
      headers: {
        ...jsonHeaders(null),
        'X-Webhook-Signature': data.signature,
      },
      tags: { name: 'POST /api/v1/webhooks/payments/fake' },
    },
  );
  const detail = response.status === 200 ? response.json('detail') : null;

  if (detail === 'processed') {
    webhookProcessed.add(1);
  } else if (detail === 'ignored (duplicate event)') {
    webhookDuplicate.add(1);
  } else {
    webhookUnexpected.add(1);
    console.error(
      `unexpected webhook response: status=${response.status} body=${response.body}`,
    );
  }

  check(response, {
    'webhook returns 200': (r) => r.status === 200,
    'webhook response is processed or duplicate': () =>
      detail === 'processed' || detail === 'ignored (duplicate event)',
    'webhook never returns 5xx': (r) => r.status < 500,
  });
}

export function teardown(data) {
  const orderResponse = http.get(api(`/orders/${data.orderId}`), {
    headers: jsonHeaders(data.customerToken),
    tags: { name: 'GET /api/v1/orders/:id' },
  });
  check(orderResponse, {
    'order was paid by webhook': (r) => r.status === 200 && r.json('status') === 'paid',
    'paid timestamp persisted': (r) => r.status === 200 && Boolean(r.json('paid_at')),
  });

  const productResponse = http.get(api(`/products/${data.productSlug}`), {
    headers: jsonHeaders(null),
    tags: { name: 'GET /api/v1/products/:slug' },
  });
  check(productResponse, {
    'stock decremented once by checkout': (r) => r.status === 200 && r.json('stock') === 1,
  });
  console.log(
    `run=${data.run} order_status=${orderResponse.json('status')} final_stock=${productResponse.json('stock')}`,
  );
}
