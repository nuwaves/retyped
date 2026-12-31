import { NextRequest } from 'next/server';
import { describe, expect, it } from 'vitest';
import { middleware } from '../../middleware';
import { isPublicAddress, isPublicUrl } from './publicHost';

const resolvesTo = (...addresses: string[]) => async () =>
  addresses.map((address) => ({ address }));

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

describe('isPublicUrl', () => {
  it('accepts a public host', async () => {
    expect(
      await isPublicUrl('https://cdn.example.com/a.jpg', resolvesTo('1.1.1.1'))
    ).toBe(true);
  });

  it('refuses a name that resolves to any other address', async () => {
    expect(
      await isPublicUrl(
        'https://cdn.example.com/a.jpg',
        resolvesTo('1.1.1.1', '10.0.0.1')
      )
    ).toBe(false);
  });

  it('refuses local hosts in any spelling', async () => {
    for (const url of [
      'http://localhost/a.jpg',
      'http://backend:8000/a.jpg',
      'http://db.internal/a.jpg',
      'http://host.tail1234.ts.net./a.jpg',
      'http://127.1/a.jpg',
      'http://2130706433/a.jpg',
      'http://[::1]/a.jpg',
      'file:///etc/hostname',
      'nonsense',
    ]) {
      expect(await isPublicUrl(url, resolvesTo('1.1.1.1')), url).toBe(false);
    }
  });
});

describe('image middleware', () => {
  const run = (url: string) =>
    middleware(
      new NextRequest(
        `http://web/_next/image?w=64&q=75&url=${encodeURIComponent(url)}`
      )
    );

  it('refuses a host that is not public', async () => {
    expect((await run('http://127.0.0.1/a.png')).status).toBe(400);
  });

  it('passes public hosts and local files to Next', async () => {
    for (const url of ['https://1.1.1.1/a.png', '/retyped.png']) {
      const response = await run(url);
      expect(response.headers.get('x-middleware-next'), url).toBe('1');
    }
  });
});
