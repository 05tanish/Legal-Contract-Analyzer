
import http from 'k6/http';
import { check, sleep } from 'k6';

const BASE_URL = 'http://127.0.0.1:8000';

// Load PDF once during test initialization
const pdf = open('../docs/SampleContract-Shuttle.pdf', 'b');

export const options = {
  vus: 1,
  iterations: 5,
};

export default function () {
  const response = http.post(
    `${BASE_URL}/api/v1/contracts/upload`,
    {
      file: http.file(
        pdf,
        'SampleContract-Shuttle.pdf',
        'application/pdf'
      ),
    },
    {
      headers: {
        Accept: '*/*',
      },
      tags: {
        endpoint: 'contract-upload',
      },
    }
  );

  let body = {};

  try {
    body = response.json();
  } catch (error) {
    console.log('Invalid JSON response');
  }

  check(response, {
    'upload successful': (r) => r.status === 200,
    'contract ID received': () => !!body.id,
    'contract status READY': () => body.status === 'READY',
    'guest upload confirmed': () => body.is_guest === true,
  });

  sleep(2);
}
