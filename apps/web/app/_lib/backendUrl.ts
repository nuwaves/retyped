/**
 * Builds the backend URL for a proxied request. Returns null unless the result
 * is a path under the backend's /api/v1/.
 */
export function backendApiUrl(
  backend: string,
  segments: string[],
  trailingSlash: boolean
): URL | null {
  const plain = segments.every(
    (segment) => segment !== '.' && segment !== '..' && !/[/\\]/.test(segment)
  );
  if (!plain) return null;

  const root = new URL('api/v1/', backend);
  const path = segments.map(encodeURIComponent).join('/');
  const url = new URL(`${root.pathname}${path}${trailingSlash ? '/' : ''}`, root);
  if (url.origin !== root.origin || !url.pathname.startsWith(root.pathname)) {
    return null;
  }
  return url;
}
