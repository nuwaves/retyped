import { describe, expect, it, vi } from 'vitest';
import { imageStream } from './imageStream';

const image = () => ({
  body: Buffer.alloc(200_000, 7),
  contentType: 'image/png',
  maxAge: 0,
  release: vi.fn(),
});

describe('imageStream', () => {
  it('sends the whole image, then releases it', async () => {
    const source = image();
    const sent = await new Response(imageStream(source)).arrayBuffer();
    expect(Buffer.from(sent).equals(source.body)).toBe(true);
    expect(source.release).toHaveBeenCalledTimes(1);
  });

  it('releases the image when the reader is too slow or leaves', async () => {
    const slow = image();
    const reader = imageStream(slow, 50).getReader();
    const { value } = await reader.read();
    // What is queued is a copy, not a view of the image.
    expect(value!.buffer.byteLength).toBeLessThan(slow.body.length);
    await new Promise((done) => setTimeout(done, 100));
    expect(slow.release).toHaveBeenCalled();
    await expect(reader.read()).rejects.toThrow('too slowly');

    const gone = image();
    await imageStream(gone).cancel();
    expect(gone.release).toHaveBeenCalled();
  });
});
