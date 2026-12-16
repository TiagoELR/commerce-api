import http from 'k6/http';

export const API_PREFIX = '/api/v1';
export const DEFAULT_PASSWORD = 'Load-Test-Password-123';

export function baseUrl() {
  return (__ENV.BASE_URL || 'http://127.0.0.1:8000').replace(/\/$/, '');
}

export function api(path) {
  return `${baseUrl()}${API_PREFIX}${path}`;
}

export function envInt(name, fallback) {
  const raw = __ENV[name];
  if (raw === undefined || raw === '') {
    return fallback;
  }
  const parsed = Number.parseInt(raw, 10);
  if (Number.isNaN(parsed)) {
    throw new Error(`Environment variable ${name} must be an integer, got ${raw}`);
  }
  return parsed;
}

export function loadUsersCount() {
  return envInt('LOAD_USERS', 30);
}

export function loadPassword() {
  return __ENV.LOAD_PASSWORD || DEFAULT_PASSWORD;
}

export function adminEmail() {
  return __ENV.LOAD_ADMIN_EMAIL || 'load-admin@load.example.com';
}

export function userEmail(index) {
  // index is 0-based; deterministic format shared with scripts/seed_load.py.
  return `load-user-${String(index + 1).padStart(3, '0')}@load.example.com`;
}

export function uniqueRunId() {
  if (__ENV.RUN_ID) {
    return __ENV.RUN_ID;
  }
  const timestamp = Date.now().toString(36);
  const random = Math.floor(Math.random() * 1e8).toString(36);
  return `${timestamp}${random}`;
}

export function clientIp(channel, iteration, subnet) {
  // 198.18.0.0/15 is reserved for benchmarking (RFC 2544). Each request can
  // use a distinct source identity so per-IP rate limits do not throttle a
  // staging load test; production rate limits still apply to real clients.
  const block = subnet || '198.18';
  const c = ((channel - 1) % 240) + 10;
  const d = (iteration % 250) + 1;
  return `${block}.${c}.${d}`;
}

export function setupIp(channel, seed) {
  // Vary setup login source IPs per run so repeated runs within the login
  // rate-limit window do not collide.
  let hash = 0;
  for (let i = 0; i < seed.length; i += 1) {
    hash = (hash * 31 + seed.charCodeAt(i)) % 250;
  }
  return clientIp(channel, hash);
}

export function jsonHeaders(token, ip) {
  const headers = { 'Content-Type': 'application/json' };
  if (__ENV.HOST_HEADER) {
    // Local Docker runs reach the host through host.docker.internal while the
    // API's TrustedHostMiddleware allows the loopback host name.
    headers.Host = __ENV.HOST_HEADER;
  }
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  if (ip) {
    headers['X-Forwarded-For'] = ip;
  }
  return headers;
}

export function shippingAddress() {
  return {
    recipient: 'Load Tester',
    line1: 'Rua de Carga, 100',
    city: 'Sao Paulo',
    state: 'SP',
    postal_code: '01000-000',
    country: 'BR',
  };
}

export function parseJson(response) {
  try {
    return response.json();
  } catch (_error) {
    return null;
  }
}

export function login(email, password, ip) {
  return http.post(
    api('/auth/login'),
    JSON.stringify({ email, password }),
    { headers: jsonHeaders(null, ip), tags: { name: 'POST /api/v1/auth/login' } },
  );
}

export function loginToken(email, password, ip) {
  const response = login(email, password, ip);
  if (response.status !== 200) {
    throw new Error(`Login failed for ${email}: ${response.status} ${response.body}`);
  }
  const token = response.json('access_token');
  if (!token) {
    throw new Error(`Login response for ${email} did not include an access token`);
  }
  return token;
}

export function clearCart(token, ip) {
  const response = http.del(api('/cart'), null, {
    headers: jsonHeaders(token, ip),
    tags: { name: 'DELETE /api/v1/cart' },
  });
  if (response.status !== 200) {
    throw new Error(`Cart cleanup failed: ${response.status} ${response.body}`);
  }
}

export function createRunProduct(adminToken, { name, sku, price, stock }) {
  const response = http.post(
    api('/admin/products'),
    JSON.stringify({ name, sku, price, stock }),
    { headers: jsonHeaders(adminToken), tags: { name: 'POST /api/v1/admin/products' } },
  );
  if (response.status !== 201) {
    throw new Error(`Product setup failed: ${response.status} ${response.body}`);
  }
  return response.json();
}

export function createRunCoupon(adminToken, { code, type, value, maxUses, minSubtotal }) {
  const payload = {
    code,
    type,
    value,
    max_uses: maxUses,
    min_subtotal: minSubtotal || '0.00',
  };
  const response = http.post(
    api('/admin/coupons'),
    JSON.stringify(payload),
    { headers: jsonHeaders(adminToken), tags: { name: 'POST /api/v1/admin/coupons' } },
  );
  if (response.status !== 201) {
    throw new Error(`Coupon setup failed: ${response.status} ${response.body}`);
  }
  return response.json();
}
