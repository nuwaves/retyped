export interface Hold {
  /** Gives back all but `amount`. */
  shrink(amount: number): void;
  release(): void;
}

export class BusyError extends Error {}

/** A first-come, first-served limit on how much of something is held at once. */
export class Limiter {
  private used = 0;
  private readonly queue: { amount: number; start: () => void }[] = [];

  constructor(private readonly capacity: number) {}

  /** Waits for room, until `signal` aborts. */
  acquire(amount: number, signal: AbortSignal): Promise<Hold> {
    return new Promise((done, fail) => {
      if (signal.aborted) return fail(new BusyError());
      let held = Math.min(amount, this.capacity);
      const shrink = (to: number) => {
        if (to >= held) return;
        this.used -= held - to;
        held = to;
        this.next();
      };
      const giveUp = () => {
        this.queue.splice(this.queue.indexOf(waiter), 1);
        fail(new BusyError());
        this.next();
      };
      const waiter = {
        amount: held,
        start: () => {
          signal.removeEventListener('abort', giveUp);
          this.used += held;
          done({ shrink, release: () => shrink(0) });
        },
      };
      signal.addEventListener('abort', giveUp, { once: true });
      this.queue.push(waiter);
      this.next();
    });
  }

  private next() {
    while (this.queue.length && this.used + this.queue[0].amount <= this.capacity) {
      this.queue.shift()!.start();
    }
  }
}
