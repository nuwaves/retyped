import { NextRequest } from 'next/server';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/app/_config/env', () => ({ DJANGO_BACKEND: 'http://backend:8000' }));

import { GET } from './route';

const call = (path: string[]) =>
  GET(new NextRequest('http://web/api/proxy/x?page=2'), {
    params: Promise.resolve({ path }),
  });

describe('API proxy', () => {
  afterEach(() => vi.unstubAllGlobals());

  const backend = () => {
    const fetch = vi.fn(
      async () =>
        new Response('{}', {
          headers: { 'content-type': 'application/json', 'set-cookie': 'a=1' },
        })
    );
    vi.stubGlobal('fetch', fetch);
    return fetch;
  };

  it('forwards API paths without backend cookies', async () => {
    const fetch = backend();
    const response = await call(['podcasts']);
    expect(fetch).toHaveBeenCalledWith(
      'http://backend:8000/api/v1/podcasts?page=2',
      expect.anything()
    );
    expect(response.headers.get('content-type')).toBe('application/json');
    expect(response.headers.get('set-cookie')).toBeNull();
  });

  it('only forwards paths under the API', async () => {
    const fetch = backend();
    const response = await call(['podcasts', '..', 'other']);
    expect(response.status).toBe(404);
    expect(fetch).not.toHaveBeenCalled();
  });
});
