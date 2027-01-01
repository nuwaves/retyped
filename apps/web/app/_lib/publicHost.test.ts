import { describe, expect, it } from 'vitest';
import { isAllowedHost, isPublicAddress } from './publicHost';

describe('isPublicAddress', () => {
  it('accepts public addresses', () => {
    for (const a of ['1.1.1.1', '93.184.216.34', '2606:4700:4700::1111']) {
      expect(isPublicAddress(a), a).toBe(true);
    }
  });

  it('refuses everything else', () => {
    for (const a of [
      '127.0.0.1',
      '10.1.2.3',
      '172.18.0.2',
      '192.168.0.1',
      '169.254.169.254',
      '100.64.0.1',
      '0.0.0.0',
      '255.255.255.255',
      '::1',
      '::',
      'fd00::1',
      'fe80::1',
      '::ffff:127.0.0.1',
      '::ffff:7f00:1',
      '64:ff9b::a00:1',
      '2002:7f00:1::',
      'not-an-address',
    ]) {
      expect(isPublicAddress(a), a).toBe(false);
    }
  });
});

describe('isAllowedHost', () => {
  const host = (url: string) => new URL(url).hostname;

  it('accepts public names and addresses', () => {
    for (const url of ['https://cdn.example.com', 'http://1.1.1.1']) {
      expect(isAllowedHost(host(url)), url).toBe(true);
    }
  });

  it('refuses local hosts in any spelling', () => {
    for (const url of [
      'http://localhost',
      'http://backend:8000',
      'http://db.internal',
      'http://host.tail1234.ts.net.',
      'http://127.1',
      'http://2130706433',
      'http://0x7f.0.0.1',
      'http://017700000001',
      'http://[::1]',
      'http://[::ffff:127.0.0.1]',
    ]) {
      expect(isAllowedHost(host(url)), url).toBe(false);
    }
  });
});
