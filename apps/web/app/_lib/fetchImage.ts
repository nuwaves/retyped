import dns, { type LookupAddress } from 'node:dns';
import http, { type IncomingMessage } from 'node:http';
import https from 'node:https';
import type { LookupFunction } from 'node:net';
import { pipeline, type Readable } from 'node:stream';
import zlib from 'node:zlib';
import { BusyError, Limiter, type Hold } from './limiter';
import { isAllowedHost, isPublicAddress } from './publicHost';

export interface FetchImageOptions {
  /** Total time for DNS, redirects and the download. */
  timeoutMs?: number;
  maxBytes?: number;
  maxRedirects?: number;
  resolve?: (host: string) => Promise<LookupAddress[]>;
  isAllowedAddress?: (address: string) => boolean;
  limits?: FetchLimits;
}

export interface FetchedImage {
  body: Buffer;
  contentType: string;
  /** Seconds the source allows the image to be cached. */
  maxAge: number;
}

export interface LeasedImage extends FetchedImage {
  /** Call once the body has been sent or dropped, to make room for others. */
  release: () => void;
}

interface Download {
  image: FetchedImage;
  held: Pick<Hold, 'release'>;
}

/** What all requests share: connections, buffered bytes and downloads under way. */
export function createLimits({ downloads = 32, bytes = 96_000_000 } = {}) {
  return {
    downloads: new Limiter(downloads),
    bytes: new Limiter(bytes),
    pending: new Map<string, { users: number; result: Promise<Download> }>(),
  };
}

export type FetchLimits = ReturnType<typeof createLimits>;

const sharedLimits = createLimits();

export class ImageFetchError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

// Held for a download of unstated size, until it grows past this.
const UNSTATED_BYTES = 1_000_000;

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
      // Extra leading slashes would otherwise be read as naming a host.
      const local = value.replace(/^[\/\\]+/, '/');
      return decodeURIComponent(new URL(local, 'http://local').pathname).replace(/\/+/g, '/');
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

function decoderFor(encoding: string) {
  if (['gzip', 'x-gzip', 'deflate'].includes(encoding)) return zlib.createUnzip();
  if (encoding === 'br') return zlib.createBrotliDecompress();
  return null;
}

/**
 * Downloads a remote image from a public host. Every redirect is checked, and
 * each connection goes to an address that was checked when it was resolved.
 * Requests for a URL that is already downloading share that download.
 */
export async function fetchImage(
  value: string,
  options: FetchImageOptions = {}
): Promise<LeasedImage> {
  const { pending } = options.limits ?? sharedLimits;
  let shared = pending.get(value);
  if (!shared) {
    shared = { users: 0, result: download(value, options).finally(() => pending.delete(value)) };
    pending.set(value, shared);
  }
  const current = shared;
  current.users++;
  const { image, held } = await current.result;
  let released = false;
  const release = () => {
    if (released) return;
    released = true;
    if (--current.users === 0) held.release();
  };
  return { ...image, release };
}

async function download(
  value: string,
  {
    timeoutMs = 7_000,
    maxBytes = 15_000_000,
    maxRedirects = 5,
    resolve = resolveAll,
    isAllowedAddress = isPublicAddress,
    limits = sharedLimits,
  }: FetchImageOptions
): Promise<Download> {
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

  // Settles by the deadline whatever the server does with the connection.
  const get = (url: URL) =>
    new Promise<IncomingMessage>((done, fail) => {
      const client = url.protocol === 'https:' ? https : http;
      const expire = () => {
        request.destroy();
        fail(signal.reason);
      };
      // A fresh connection per request, so `lookup` always applies.
      const request = client.get(
        url,
        { agent: false, lookup, signal, headers: REQUEST_HEADERS },
        done
      );
      request.on('error', fail);
      request.on('upgrade', (_response, socket) => {
        socket.destroy();
        fail(new ImageFetchError(502, 'Image request failed'));
      });
      signal.addEventListener('abort', expire, { once: true });
    });

  let slot: Hold | undefined;
  const holds: Hold[] = [];
  const held = { release: () => holds.forEach((hold) => hold.release()) };
  const reserve = async (amount: number) =>
    holds.push(await limits.bytes.acquire(amount, signal));
  try {
    let url = parse(value, undefined, isAllowedAddress);
    slot = await limits.downloads.acquire(1, signal);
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

      const encoding = (response.headers['content-encoding'] ?? '').trim().toLowerCase();
      const decoder = decoderFor(encoding);
      // The final size, when the server states it and nothing needs decompressing.
      const length = response.headers['content-length'];
      const declared = !decoder && length !== undefined ? Number(length) : undefined;
      if (declared !== undefined && declared > maxBytes) {
        response.destroy();
        throw new ImageFetchError(413, 'Image is too large');
      }
      const first = declared ?? Math.min(UNSTATED_BYTES, maxBytes);
      try {
        await reserve(first);
      } catch (error) {
        response.destroy();
        throw error;
      }

      const source: Readable = decoder ? pipeline(response, decoder, () => {}) : response;
      // A stated size is filled in place, so the image is never held twice.
      const whole = declared === undefined ? undefined : Buffer.alloc(declared);
      const chunks: Buffer[] = [];
      let size = 0;
      // Leaving the loop early also closes the connection.
      for await (const chunk of source) {
        signal.throwIfAborted();
        if (size + chunk.length > maxBytes) throw new ImageFetchError(413, 'Image is too large');
        // Room for the largest allowed, so that no download waits more than once.
        if (size + chunk.length > first && holds.length === 1) await reserve(maxBytes - first);
        if (whole) whole.set(chunk, size);
        else chunks.push(chunk);
        size += chunk.length;
      }
      if (declared !== undefined && size !== declared) {
        throw new ImageFetchError(502, 'Image request failed');
      }
      const body = whole ?? Buffer.concat(chunks, size);
      holds[0].shrink(size);
      holds[1]?.shrink(Math.max(size - first, 0));
      const contentType = imageType(body);
      if (!contentType) throw new ImageFetchError(415, 'Not a supported image');

      const maxAge = /max-age=(\d+)/.exec(response.headers['cache-control'] ?? '');
      const image = { body, contentType, maxAge: maxAge ? Number(maxAge[1]) : 0 };
      return { image, held };
    }
  } catch (error) {
    held.release();
    if (error instanceof BusyError) throw new ImageFetchError(503, 'Too many images at once');
    if (signal.aborted) throw new ImageFetchError(504, 'Image request timed out');
    if (error instanceof ImageFetchError) throw error;
    throw new ImageFetchError(502, 'Image request failed');
  } finally {
    slot?.release();
  }
}
