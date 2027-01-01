import { describe, expect, it, vi } from 'vitest';

vi.mock('@/app/_config/env', () => ({ DJANGO_BACKEND: 'http://backend:8000' }));

import { authOptions } from './authOptions';

const session = (token: object) =>
  (authOptions.callbacks!.session as unknown as (args: object) => {
    backendToken?: Record<string, unknown>;
  })({ session: { expires: '' }, token });

describe('session callback', () => {
  it('gives the browser the access token only', () => {
    const backendToken = {
      access_token: 'access',
      refresh_token: 'refresh',
      expires_in: 60,
      user: { email: 'a@example.com' },
    };
    expect(session({ backendToken }).backendToken).toEqual({
      access_token: 'access',
      expires_in: 60,
      user: { email: 'a@example.com' },
    });
    // The stored token is left as it was.
    expect(backendToken.refresh_token).toBe('refresh');
  });

  it('works when there is no backend token', () => {
    expect(session({}).backendToken).toBeUndefined();
  });
});
