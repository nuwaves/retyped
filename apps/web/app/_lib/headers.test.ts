import { describe, expect, it, vi } from 'vitest';

vi.mock('@/app/_config/env', () => ({ DJANGO_BACKEND: 'http://backend:8000' }));

import nextConfig from '../../next.config';

describe('response headers', () => {
  it('are set on every path', async () => {
    const rules = await nextConfig.headers!();
    const all = rules.find((rule) => rule.source === '/:path*')!;
    const headers = Object.fromEntries(all.headers.map((h) => [h.key, h.value]));

    expect(headers['Strict-Transport-Security']).toContain('max-age=');
    expect(headers['Content-Security-Policy']).toBe("frame-ancestors 'self'");
    expect(headers['X-Frame-Options']).toBe('SAMEORIGIN');
    expect(headers['X-Content-Type-Options']).toBe('nosniff');
    expect(headers['Referrer-Policy']).toBe('strict-origin-when-cross-origin');
  });
});
