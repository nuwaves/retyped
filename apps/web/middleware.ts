import { NextRequest, NextResponse } from 'next/server';
import { isPublicUrl } from '@/app/_lib/publicHost';

/**
 * Podcast artwork comes from many hosts, so next.config allows any of them for
 * the image optimizer. This limits it to hosts on the public internet.
 */
export async function middleware(request: NextRequest) {
  const urls = request.nextUrl.searchParams.getAll('url');
  // A path on this site is served by the site. Next rejects anything but one url.
  const remote = urls.length === 1 && !/^\/(?!\/)/.test(urls[0]);
  if (remote && !(await isPublicUrl(urls[0]))) {
    return new NextResponse('"url" parameter is not allowed', { status: 400 });
  }
  return NextResponse.next();
}

export const config = {
  runtime: 'nodejs',
  // Everything Next hands to the image optimizer starts with this.
  matcher: ['/(_next/image.*)'],
};
