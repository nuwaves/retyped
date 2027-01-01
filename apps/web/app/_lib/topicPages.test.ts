import { NextRequest } from 'next/server';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/app/_config/env', () => ({ DJANGO_BACKEND: 'http://backend:8000' }));

import { GET } from '@/app/api/proxy/[...path]/route';
import { appendNew, fetchTopicPage } from './topicPages';

describe('category load more', () => {
  afterEach(() => vi.unstubAllGlobals());

  // Browser requests go through the real proxy route; only Django is faked.
  const stubFetch = (status = 200) => {
    const backend: string[] = [];
    vi.stubGlobal('fetch', async (input: string, init?: RequestInit) => {
      if (!input.startsWith('/api/proxy/')) {
        backend.push(input);
        return new Response('{"next":null,"results":[]}', { status });
      }
      const request = new NextRequest(`http://web${input}`, {
        headers: init?.headers,
      });
      const path = request.nextUrl.pathname.slice('/api/proxy/'.length).split('/');
      return GET(request, { params: Promise.resolve({ path }) });
    });
    return backend;
  };

  it.each(['episodes', 'quotes'] as const)('asks Django for more %s', async (list) => {
    const backend = stubFetch();
    await fetchTopicPage('technology', list, 20, 40);
    expect(backend).toEqual([
      `http://backend:8000/api/v1/topics/technology/${list}/?limit=20&offset=40`,
    ]);
  });

  it('throws when the request fails', async () => {
    stubFetch(500);
    await expect(fetchTopicPage('technology', 'quotes', 20, 20)).rejects.toThrow();
  });

  it('does not show an item twice', () => {
    expect(appendNew([{ id: 1 }, { id: 2 }], [{ id: 2 }, { id: 3 }])).toEqual([
      { id: 1 },
      { id: 2 },
      { id: 3 },
    ]);
  });
});
