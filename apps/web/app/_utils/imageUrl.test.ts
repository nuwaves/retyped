import { describe, expect, it } from 'vitest';
import { ensureHttps } from './imageUrl';

describe('ensureHttps', () => {
  it('returns empty for missing input', () => {
    expect(ensureHttps(null)).toBe('');
    expect(ensureHttps(undefined)).toBe('');
  });
  it('upgrades http and adds a missing scheme', () => {
    expect(ensureHttps('http://a.com/x.png')).toBe('https://a.com/x.png');
    expect(ensureHttps('a.com/x.png')).toBe('https://a.com/x.png');
  });
  it('leaves https and protocol-relative URLs alone', () => {
    expect(ensureHttps('https://a.com/x.png')).toBe('https://a.com/x.png');
    expect(ensureHttps('//a.com/x.png')).toBe('//a.com/x.png');
  });
});
