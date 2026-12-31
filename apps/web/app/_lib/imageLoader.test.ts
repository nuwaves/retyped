import { describe, expect, it } from 'vitest';
import imageLoader from './imageLoader';

const source = (src: string) =>
  new URL(imageLoader({ src, width: 64 }), 'http://web').searchParams.get('url');

describe('imageLoader', () => {
  it('sends remote images through /api/artwork', () => {
    for (const [src, remote] of [
      ['https://cdn.example.com/a.jpg?x=1&y=2', 'https://cdn.example.com/a.jpg?x=1&y=2'],
      ['HTTP://cdn.example.com/a.jpg', 'HTTP://cdn.example.com/a.jpg'],
      ['//cdn.example.com/a.jpg', 'https://cdn.example.com/a.jpg'],
    ]) {
      expect(source(src)).toBe(`/api/artwork?url=${encodeURIComponent(remote)}`);
    }
  });

  it('leaves local images as they are', () => {
    expect(source('/placeholder-podcast.png')).toBe('/placeholder-podcast.png');
  });
});
