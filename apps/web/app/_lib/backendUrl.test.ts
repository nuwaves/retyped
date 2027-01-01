import { describe, expect, it } from 'vitest';
import { backendApiUrl } from './backendUrl';

const backend = 'http://backend:8000';
const href = (segments: string[], slash = false) =>
  backendApiUrl(backend, segments, slash)?.href ?? null;

describe('backendApiUrl', () => {
  it('builds API URLs', () => {
    expect(href(['podcasts'])).toBe('http://backend:8000/api/v1/podcasts');
    expect(href(['episodes', 'a-show'], true)).toBe(
      'http://backend:8000/api/v1/episodes/a-show/'
    );
  });

  it('keeps each segment as one literal segment', () => {
    expect(href(['café', 'a b'])).toBe(
      'http://backend:8000/api/v1/caf%C3%A9/a%20b'
    );
    expect(href(['q?x=1', 'h#y'])).toBe(
      'http://backend:8000/api/v1/q%3Fx%3D1/h%23y'
    );
    expect(href(['%2e%2e', 'b'])).toBe(
      'http://backend:8000/api/v1/%252e%252e/b'
    );
    expect(href(['.\t.', 'b'])).toBe('http://backend:8000/api/v1/.%09./b');
  });

  it('refuses segments that are not plain path segments', () => {
    for (const segment of ['.', '..', 'a/b', '../x', 'a\\b', '..\\x']) {
      expect(href(['podcasts', segment])).toBeNull();
    }
  });
});
