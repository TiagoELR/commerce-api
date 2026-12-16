import { check } from 'k6';
import {
  clientIp,
  envInt,
  loadPassword,
  loadUsersCount,
  login,
  userEmail,
} from '../lib.js';

const vus = envInt('VUS', 3);
const duration = __ENV.DURATION || '15s';
const users = loadUsersCount();
const password = loadPassword();

if (vus > users) {
  throw new Error(`VUS (${vus}) must be <= LOAD_USERS (${users}); re-run the seed script`);
}

export const options = {
  scenarios: {
    login: {
      executor: 'constant-vus',
      vus,
      duration,
      gracefulStop: '10s',
    },
  },
  thresholds: {
    checks: ['rate>0.99'],
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<1500', 'p(99)<3000'],
  },
};

export default function () {
  const email = userEmail((__VU - 1 + __ITER) % users);
  const response = login(email, password, clientIp(__VU, __ITER, '198.19'));
  check(response, {
    'login returns 200': (r) => r.status === 200,
    'login returns access token': (r) => r.status === 200 && Boolean(r.json('access_token')),
    'login returns refresh token': (r) => r.status === 200 && Boolean(r.json('refresh_token')),
  });
}
