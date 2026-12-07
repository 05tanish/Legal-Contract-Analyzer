
import http from 'k6/http';
import { check } from 'k6';

export const options = {
  stages: [
    { duration: '30s', target: 50 },
    { duration: '30s', target: 100 },
    { duration: '30s', target: 200 },
    { duration: '2m', target: 200 },
    { duration: '30s', target: 0 },
  ],
};

export default function () {
  const response = http.post(
    'http://localhost:8000/api/v1/auth/login',
    JSON.stringify({
      email: __ENV.TEST_EMAIL,
      password: __ENV.TEST_PASSWORD,
    }),
    {
      headers: {
        'Content-Type': 'application/json',
      },
    }
  );

  check(response, {
    'login successful': (r) => r.status === 200,
    'access token received': (r) =>
      !!r.json('access_token'),
    'user details received': (r) =>
      !!r.json('user.id'),
  });
}
