/**
 * next/image loader. Remote images are passed to the optimizer through
 * /api/artwork, and local ones directly.
 */
export default function imageLoader({
  src,
  width,
  quality,
}: {
  src: string;
  width: number;
  quality?: number;
}): string {
  const remote = /^(https?:)?\/\//i.test(src);
  const source = remote
    ? `/api/artwork?url=${encodeURIComponent(src.startsWith('//') ? `https:${src}` : src)}`
    : src;
  return `/_next/image?url=${encodeURIComponent(source)}&w=${width}&q=${quality || 75}`;
}
