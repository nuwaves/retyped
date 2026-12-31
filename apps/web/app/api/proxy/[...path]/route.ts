import { NextRequest, NextResponse } from 'next/server';
import { DJANGO_BACKEND } from '@/app/_config/env';
import { backendApiUrl } from '@/app/_lib/backendUrl';

if (!DJANGO_BACKEND) {
  throw new Error('DJANGO_BACKEND environment variable is not configured');
}

const isDevelopment = process.env.NODE_ENV === 'development';

const ALLOWED_HEADERS = [
  'accept',
  'accept-language',
  'content-type',
  'user-agent',
  'x-trailing-slash',
  'authorization',
];

function getForwardHeaders(request: NextRequest): HeadersInit {
  const headers: HeadersInit = {};

  request.headers.forEach((value, key) => {
    const normalizedKey = key.toLowerCase();
    if (ALLOWED_HEADERS.includes(normalizedKey)) {
      headers[key] = value;
    }
  });

  if (!headers['accept']) {
    headers['accept'] = 'application/json';
  }

  return headers;
}

async function proxyRequest(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  const { path } = await context.params;
  const needsTrailingSlash = request.headers.get('X-Trailing-Slash') === 'true';

  const url = backendApiUrl(DJANGO_BACKEND, path, needsTrailingSlash);
  if (!url) {
    return NextResponse.json({ error: 'Not found' }, { status: 404 });
  }
  url.search = request.nextUrl.searchParams.toString();

  if (isDevelopment) {
    console.log(`[Proxy ${request.method}]`, url.toString());
  }

  try {
    const requestInit: RequestInit = {
      method: request.method,
      headers: getForwardHeaders(request),
    };

    // Include body for methods that support it
    if (['POST', 'PUT', 'PATCH'].includes(request.method)) {
      requestInit.body = await request.text();
    }

    const response = await fetch(url.toString(), requestInit);
    const proxyResponse = response.clone()

    if (!response.ok && isDevelopment) {
      const text = await proxyResponse.text();
      console.error(`Backend ${response.status}:`, text.substring(0, 200));
    }

    // Handle 401 Unauthorized - add custom header to signal client to clear session
    if (response.status === 401) {
      const responseHeaders = new Headers(response.headers);
      responseHeaders.set('X-Auth-Invalid', 'true');

      if (isDevelopment) {
        console.log('[Proxy] 401 Unauthorized - Added X-Auth-Invalid header');
      }

      return NextResponse.json(
        { error: 'Not authorized' },
        { status: 401 }
      );
    }

    // The API authenticates with the Authorization header, so backend cookies
    // are not passed on to the browser.
    const headers = new Headers(response.headers);
    headers.delete('set-cookie');

    return new Response(response.body, {
      status: response.status,
      headers,
    });
  } catch (error) {
    console.error('Proxy error:', error);
    return NextResponse.json(
      { error: 'Failed to connect to backend' },
      { status: 502 }
    );
  }
}

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyRequest(request, context);
}

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyRequest(request, context);
}

export async function PUT(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyRequest(request, context);
}

export async function PATCH(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyRequest(request, context);
}

export async function DELETE(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyRequest(request, context);
}