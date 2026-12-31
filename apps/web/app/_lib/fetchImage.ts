import dns, { type LookupAddress } from 'node:dns';
import http, { type IncomingMessage } from 'node:http';
import https from 'node:https';
import type { LookupFunction } from 'node:net';
import { isAllowedHost, isPublicAddress } from './publicHost';

export interface FetchImageOptions {
  /** Total time for DNS, redirects and the download. */
  timeoutMs?: number;
  maxBytes?: number;
  maxRedirects?: number;
  resolve?: (host: string) => Promise<LookupAddress[]>;
  isAllowedAddress?: (address: string) => boolean;
}

export interface FetchedImage {
  body: Buffer;
  contentType: string;
  /** Seconds the source allows the image to be cached. */
  maxAge: number;
}

export class ImageFetchError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

const REQUEST_HEADERS = {
  accept: 'image/*',
  'accept-encoding': 'identity',
  'user-agent': 'RetypedImageFetch/1.0',
};

const refused = () => new ImageFetchError(400, 'Image URL is not allowed');

const resolveAll = (host: string) => dns.promises.lookup(host, { all: true });

/** The type of a raster image, read from its first bytes. */
function imageType(body: Buffer): string | null {
  const ascii = (start: number, end: number) => body.toString('latin1', start, end);
  if (body[0] === 0xff && body[1] === 0xd8 && body[2] === 0xff) return 'image/jpeg';
  if (ascii(0, 8) === '\x89PNG\r\n\x1a\n') return 'image/png';
  if (ascii(0, 6) === 'GIF87a' || ascii(0, 6) === 'GIF89a') return 'image/gif';
  if (ascii(0, 4) === 'RIFF' && ascii(8, 12) === 'WEBP') return 'image/webp';
  if (ascii(4, 8) === 'ftyp' && ['avif', 'avis'].includes(ascii(8, 12))) return 'image/avif';
  return null;
}

/** Whether a URL leads back to this app's own image fetching. */
function isImageRoute(url: URL): boolean {
  const path = (value: string) => {
    try {
      return decodeURIComponent(new URL(value, 'http://local').pathname).replace(/\/+/g, '/');
    } catch {
      return '';
    }
  };
  const source = url.searchParams.get('url');
  return (
    path(url.pathname) === '/api/artwork' ||
    (path(url.pathname).startsWith('/_next/image') &&
      source !== null &&
      path(source) === '/api/artwork')
  );
}

function parse(value: string, base: URL | undefined, allowed: (a: string) => boolean): URL {
  let url: URL;
  try {
    url = new URL(value, base);
  } catch {
    throw refused();
  }
  if (
    (url.protocol !== 'http:' && url.protocol !== 'https:') ||
    url.username ||
    url.password ||
    !isAllowedHost(url.hostname, allowed) ||
    isImageRoute(url)
  ) {
    throw refused();
  }
  return url;
}

/**
 * Downloads a remote image from a public host. Every redirect is checked, and
 * each connection goes to an address that was checked when it was resolved.
 */
export async function fetchImage(
  value: string,
  {
    timeoutMs = 7_000,
    maxBytes = 15_000_000,
    maxRedirects = 5,
    resolve = resolveAll,
    isAllowedAddress = isPublicAddress,
  }: FetchImageOptions = {}
): Promise<FetchedImage> {
  const signal = AbortSignal.timeout(timeoutMs);

  // Node connects to what this returns, without resolving the name again.
  const lookup: LookupFunction = (host, options, callback) => {
    resolve(host).then(
      (found) => {
        if (!found.length || !found.every((a) => isAllowedAddress(a.address))) {
          callback(refused(), '');
        } else if (options.all) {
          callback(null, found);
        } else {
          callback(null, found[0].address, found[0].family);
        }
      },
      () => callback(new ImageFetchError(502, 'Image host did not resolve'), '')
    );
  };

  const get = (url: URL) =>
    new Promise<IncomingMessage>((done, fail) => {
      const client = url.protocol === 'https:' ? https : http;
      // A fresh connection per request, so `lookup` always applies.
      client
        .get(url, { agent: false, lookup, signal, headers: REQUEST_HEADERS }, done)
        .on('error', fail);
    });

  try {
    let url = parse(value, undefined, isAllowedAddress);
    for (let redirects = 0; ; redirects++) {
      const response = await get(url);
      const status = response.statusCode ?? 0;
      const { location } = response.headers;

      if ([301, 302, 303, 307, 308].includes(status) && location) {
        response.destroy();
        if (redirects === maxRedirects) {
          throw new ImageFetchError(502, 'Too many redirects');
        }
        url = parse(location, url, isAllowedAddress);
        continue;
      }
      if (status !== 200) {
        response.destroy();
        throw new ImageFetchError(status === 404 ? 404 : 502, 'Image request failed');
      }

      const chunks: Buffer[] = [];
      let size = 0;
      // Leaving the loop early also closes the connection.
      for await (const chunk of response) {
        size += chunk.length;
        if (size > maxBytes) throw new ImageFetchError(413, 'Image is too large');
        chunks.push(chunk);
      }
      const body = Buffer.concat(chunks);
      const contentType = imageType(body);
      if (!contentType) throw new ImageFetchError(415, 'Not a supported image');

      const maxAge = /max-age=(\d+)/.exec(response.headers['cache-control'] ?? '');
      return { body, contentType, maxAge: maxAge ? Number(maxAge[1]) : 0 };
    }
  } catch (error) {
    if (signal.aborted) throw new ImageFetchError(504, 'Image request timed out');
    if (error instanceof ImageFetchError) throw error;
    throw new ImageFetchError(502, 'Image request failed');
  }
}
