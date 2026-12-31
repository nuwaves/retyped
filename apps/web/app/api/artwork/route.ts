import { fetchImage, ImageFetchError } from '@/app/_lib/fetchImage';

/**
 * Serves remote podcast artwork from this origin, so that the image optimizer
 * only ever reads local sources.
 */
export const runtime = 'nodejs';
export const dynamic = 'force-dynamic';

export async function GET(request: Request) {
  const url = new URL(request.url).searchParams.get('url');
  try {
    const image = await fetchImage(url ?? '');
    return new Response(new Uint8Array(image.body), {
      headers: {
        'Content-Type': image.contentType,
        'Content-Length': String(image.body.length),
        'Cache-Control': `public, max-age=${image.maxAge}`,
        'Content-Security-Policy': "default-src 'none'; sandbox",
        'Cross-Origin-Resource-Policy': 'same-origin',
        'X-Content-Type-Options': 'nosniff',
      },
    });
  } catch (error) {
    const status = error instanceof ImageFetchError ? error.status : 502;
    return new Response('Image unavailable', { status });
  }
}
