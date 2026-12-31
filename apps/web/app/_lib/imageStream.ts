import type { LeasedImage } from './fetchImage';

const CHUNK_BYTES = 64 * 1024;

/**
 * The image as a stream that gives up its room once sent. A reader that takes
 * longer than `timeoutMs` is cut off, so it cannot keep the image in memory.
 */
export function imageStream(
  { body, release }: LeasedImage,
  timeoutMs = 10_000
): ReadableStream<Uint8Array> {
  let left: Buffer | null = body;
  let timer: NodeJS.Timeout | undefined;
  const drop = () => {
    clearTimeout(timer);
    left = null;
    release();
  };
  return new ReadableStream({
    start(controller) {
      timer = setTimeout(() => {
        drop();
        controller.error(new Error('Image was read too slowly'));
      }, timeoutMs);
    },
    pull(controller) {
      if (!left) return;
      // A copy, so that nothing queued for sending refers to the whole image.
      controller.enqueue(new Uint8Array(left.subarray(0, CHUNK_BYTES)));
      left = left.subarray(CHUNK_BYTES);
      if (!left.length) {
        drop();
        controller.close();
      }
    },
    cancel: drop,
  });
}
