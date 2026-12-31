import { fetchImage, ImageFetchError } from '@/app/_lib/fetchImage';
import { imageStream } from '@/app/_lib/imageStream';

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
    // A HEAD request never reads the body.
    const head = request.method === 'HEAD';
    if (head) image.release();
    return new Response(head ? null : imageStream(image), {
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
