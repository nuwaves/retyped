import http, { type RequestListener, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { afterAll, beforeAll, beforeEach, describe, expect, it } from 'vitest';
import { fetchImage, type FetchImageOptions } from './fetchImage';
import { isPublicAddress } from './publicHost';

// Loopback stand-ins: 127.0.0.2 plays a public host, 127.0.0.1 a private one.
const PUBLIC = '127.0.0.2';
const PRIVATE = '127.0.0.1';

const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg==',
  'base64'
);

let publicServer: Server;
let privateServer: Server;
let port: number;
let privateHits = 0;

const redirect = (res: http.ServerResponse, location: string) =>
  res.writeHead(302, { location }).end();

const handler: RequestListener = (req, res) => {
  const path = req.url ?? '';
  if (path === '/image.png') {
    res.writeHead(200, { 'cache-control': 'public, max-age=600' }).end(PNG);
  } else if (path === '/moved') redirect(res, '/image.png');
  else if (path === '/to-address') redirect(res, `http://${PRIVATE}:${port}/image.png`);
  else if (path === '/to-name') redirect(res, `http://inside.example.com:${port}/image.png`);
  else if (path === '/to-self') {
    redirect(res, '/_next/image?url=%2Fapi%2Fartwork%3Furl%3Dx&w=64&q=75');
  } else if (path === '/loop') redirect(res, '/loop');
  else if (path === '/silent') return;
  else if (path === '/stalls') res.writeHead(200).write(PNG);
  else if (path === '/large') res.writeHead(200).end(Buffer.concat([PNG, Buffer.alloc(2000)]));
  else if (path === '/html') {
    res.writeHead(200, { 'content-type': 'image/png' }).end('<html></html>');
  } else if (path === '/svg') {
    res.writeHead(200, { 'content-type': 'image/svg+xml' }).end('<svg xmlns="http://www.w3.org/2000/svg"/>');
  } else res.writeHead(404).end();
};

const listen = (server: Server, host: string, at: number) =>
  new Promise<number>((done, fail) => {
    server.once('error', fail);
    server.listen(at, host, () => done((server.address() as AddressInfo).port));
  });

beforeAll(async () => {
  publicServer = http.createServer(handler);
  privateServer = http.createServer((_req, res) => {
    privateHits++;
    res.end(PNG);
  });
  port = await listen(publicServer, PUBLIC, 0);
  await listen(privateServer, PRIVATE, port);
});

afterAll(() => {
  for (const server of [publicServer, privateServer]) {
    server.closeAllConnections();
    server.close();
  }
});

beforeEach(() => {
  privateHits = 0;
});

const addresses = (address: string) => [{ address, family: 4 }];

const options: FetchImageOptions = {
  isAllowedAddress: (a) => a === PUBLIC || isPublicAddress(a),
  resolve: async (host) => addresses(host === 'inside.example.com' ? PRIVATE : PUBLIC),
};

const get = (path: string, extra: FetchImageOptions = {}, host = 'art.example.com') =>
  fetchImage(`http://${host}:${port}${path}`, { ...options, ...extra });

const refusedWith = async (result: Promise<unknown>, status: number) => {
  await expect(result).rejects.toMatchObject({ status });
  expect(privateHits).toBe(0);
};

describe('fetchImage', () => {
  it('returns an image, its type and cache lifetime', async () => {
    const image = await get('/image.png');
    expect(image.body.equals(PNG)).toBe(true);
    expect(image).toMatchObject({ contentType: 'image/png', maxAge: 600 });
  });

  it('follows redirects between public hosts', async () => {
    expect((await get('/moved')).contentType).toBe('image/png');
  });

  it('checks every redirect', async () => {
    await refusedWith(get('/to-address'), 400);
    await refusedWith(get('/to-name'), 400);
  });

  it('stops a redirect loop', async () => {
    await refusedWith(get('/loop'), 502);
  });

  it('does not fetch from its own image routes', async () => {
    await refusedWith(get('/to-self'), 400);
    for (const path of [
      '/api/artwork?url=x',
      '/api/%61rtwork?url=x',
      '/_next/image?url=%2Fapi%2Fx%2F..%2Fartwork',
    ]) {
      await refusedWith(get(path), 400);
    }
  });

  it('connects to the address it checked', async () => {
    let lookups = 0;
    // The name moves to a private address after the first answer.
    const resolve = async () => addresses(lookups++ === 0 ? PUBLIC : PRIVATE);

    expect((await get('/image.png', { resolve })).contentType).toBe('image/png');
    expect(lookups).toBe(1);
    expect(privateHits).toBe(0);
    await refusedWith(get('/image.png', { resolve }), 400);
  });

  it('refuses a name with any private address', async () => {
    for (const address of [PRIVATE, '10.0.0.1', '::1', '::ffff:127.0.0.1', 'fd00::1']) {
      const resolve = async () => [...addresses(PUBLIC), { address, family: 4 }];
      await refusedWith(get('/image.png', { resolve }), 400);
    }
  });

  it('refuses private, mapped and numeric addresses and other schemes', async () => {
    for (const url of [
      `http://${PRIVATE}:${port}/image.png`,
      `http://2130706433:${port}/image.png`,
      `http://127.1:${port}/image.png`,
      `http://[::ffff:127.0.0.1]:${port}/image.png`,
      `http://localhost:${port}/image.png`,
      `http://user:pw@art.example.com:${port}/image.png`,
      'file:///etc/hostname',
      '/placeholder-podcast.png',
      '',
    ]) {
      await refusedWith(fetchImage(url, options), 400);
    }
  });

  it('gives up on a slow server or resolver', async () => {
    const started = Date.now();
    await refusedWith(get('/silent', { timeoutMs: 200 }), 504);
    await refusedWith(get('/stalls', { timeoutMs: 200 }), 504);
    const resolve = () => new Promise<never>(() => {});
    await refusedWith(get('/image.png', { timeoutMs: 200, resolve }), 504);
    expect(Date.now() - started).toBeLessThan(2000);
  });

  it('limits the size', async () => {
    await refusedWith(get('/large', { maxBytes: 1000 }), 413);
  });

  it('refuses anything that is not a raster image', async () => {
    await refusedWith(get('/html'), 415);
    await refusedWith(get('/svg'), 415);
    await refusedWith(get('/missing'), 404);
  });
});
