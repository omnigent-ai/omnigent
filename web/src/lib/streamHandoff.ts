// Planned stream handoff: move a pump from a session stream to its replacement
// with nothing missed and nothing applied twice, proven by stream positions.
//
// The server marks each published event's SSE frame with `id: <token>-<seq>`. A
// stream's first frame (its ready heartbeat) and its in-flight text replay carry
// the position the stream joined at. Frames that restate state rather than
// report an event (the snapshot-on-connect, heartbeats, child-session
// summaries) carry none. A replacement opened while the old stream is still
// subscribed joins the same topic (same token), and every event after its
// joining position reaches it in order, after its snapshot-on-connect. A
// stream's ready frame and its replay share its joining position, so a position
// is complete once a later frame follows. Once the old stream has handed over a
// complete position at or past the replacement's joining one, the pump switches
// right there. At the joining position it then gets what one stream joining
// there delivers: the replacement's snapshot, then its later events. Past it, it
// drops the replacement's frames through the old stream's position, snapshot
// included: the old stream delivered all of it, and the snapshot can predate it.

/** Where a frame sits in its session's stream on one server process. */
export interface StreamPosition {
  readonly token: string;
  readonly seq: number;
}

/**
 * Parse an SSE `id:` value, `<token>-<seq>`.
 *
 * @param id - The frame's `id:`, or `null` when it had none.
 * @returns The position, or `null` for a missing or foreign id.
 */
export function parseStreamPosition(id: string | null): StreamPosition | null {
  if (id === null) return null;
  const dash = id.lastIndexOf("-");
  if (dash <= 0) return null;
  const digits = id.slice(dash + 1);
  if (!/^\d+$/.test(digits)) return null;
  const seq = Number(digits);
  return Number.isSafeInteger(seq) ? { token: id.slice(0, dash), seq } : null;
}

/**
 * Whether a stream that delivered through `delivered` has delivered everything
 * up to `position`: the same topic, and at least as far.
 */
export function deliveredThrough(
  delivered: StreamPosition | null,
  position: StreamPosition,
): boolean {
  return delivered !== null && delivered.token === position.token && delivered.seq >= position.seq;
}

/**
 * How {@link SpliceableSseBody.switchAt} ended: switched at the replacement's joining
 * position, or past it where the old connection stood; `behind` when the old connection
 * never got there in time, so the replacement holds nothing it handed over; `unusable`
 * when the replacement joined another topic or the wait was aborted.
 */
export type SwitchOutcome = "at" | "past" | "behind" | "unusable";

/** One SSE frame: its lines, each ending in `\n`, without the blank line that ends it. */
export interface SseFrame {
  readonly text: string;
  readonly id: string | null;
}

// As an SSE parser reads it: the last `id:` field wins, and one containing NUL is ignored.
function frameId(text: string): string | null {
  let id: string | null = null;
  for (const raw of text.split("\n")) {
    const line = raw.endsWith("\r") ? raw.slice(0, -1) : raw;
    if (line.startsWith("id:")) {
      const value = line.slice(3).startsWith(" ") ? line.slice(4) : line.slice(3);
      if (!value.includes("\0")) id = value;
    }
  }
  return id;
}

/** Reads whole SSE frames off one response body. */
export class SseFrameReader {
  private readonly reader: ReadableStreamDefaultReader<Uint8Array>;
  private readonly decoder = new TextDecoder("utf-8");
  private buffer = "";
  // Where the frame being assembled has been split into lines: its unfinished line starts here.
  private scanned = 0;
  // Where the next newline search starts: past the unfinished line's text already searched.
  private searched = 0;

  constructor(body: ReadableStream<Uint8Array>) {
    this.reader = body.getReader();
  }

  /**
   * The next frame.
   *
   * @returns The frame, or `null` once the body ends (a trailing partial frame
   *   is dropped, as the SSE parser drops it).
   * @throws When the body errors.
   */
  async next(): Promise<SseFrame | null> {
    for (;;) {
      const frame = this.takeFrame();
      if (frame !== null) return frame;
      // Sequential by design: each read waits for the next chunk.
      // eslint-disable-next-line no-await-in-loop
      const { done, value } = await this.reader.read();
      if (done) return null;
      this.buffer += this.decoder.decode(value, { stream: true });
    }
  }

  /** Stop reading and close the body. */
  cancel(): void {
    this.reader.cancel().catch(() => {});
  }

  private takeFrame(): SseFrame | null {
    for (;;) {
      const newline = this.buffer.indexOf("\n", Math.max(this.scanned, this.searched));
      if (newline === -1) {
        // A line split across many chunks is searched once, not once per chunk.
        this.searched = this.buffer.length;
        return null;
      }
      const line = this.buffer.slice(this.scanned, newline);
      if (line === "" || line === "\r") {
        const text = this.buffer.slice(0, this.scanned);
        this.buffer = this.buffer.slice(newline + 1);
        this.scanned = 0;
        this.searched = 0;
        return { text, id: frameId(text) };
      }
      this.scanned = newline + 1;
    }
  }
}

/**
 * The bytes a stream pump parses: whole frames from its live connection, and the
 * position of the last one handed over.
 *
 * A planned recycle switches it to a replacement connection with
 * {@link SpliceableSseBody.switchAt}, right after the old connection hands over a
 * complete position at or past the replacement's joining one. Frames already handed
 * over are still parsed; the replacement's frames up to that position are dropped.
 */
export class SpliceableSseBody {
  /** Pass to the SSE parser in place of the response body. */
  readonly body: ReadableStream<Uint8Array>;
  private source: SseFrameReader;
  private generation = 0;
  private delivered: StreamPosition | null = null;
  // The first position handed over, which a stream's ready frame and replay share.
  private joinedSeq: number | null = null;
  // Whether every frame at `delivered` has been handed over.
  private complete = false;
  private skipThrough: StreamPosition | null = null;
  // After a switch past the joining position: drop everything through the replacement's frame here.
  private restatedThrough: StreamPosition | null = null;
  private readonly waiters = new Set<() => void>();
  private readonly encoder = new TextEncoder();

  constructor(source: SseFrameReader) {
    this.source = source;
    this.body = new ReadableStream<Uint8Array>({
      pull: (controller) => this.pull(controller),
      cancel: () => this.source.cancel(),
    });
  }

  /** Position of the last positioned frame handed to the parser, or `null` before one. */
  get position(): StreamPosition | null {
    return this.delivered;
  }

  /**
   * Continue from `next`, a replacement that joined at `position` and whose first frame
   * has already been read, right after the old connection hands over a complete position
   * at or past it: at once if it already has, else as it does, before any later frame of
   * its own. Closes the old connection's body.
   *
   * @returns Where it switched; `behind` after `timeoutMs` short of `position`;
   *   `unusable` for another topic's position or when `signal` aborts.
   */
  switchAt(
    position: StreamPosition,
    next: SseFrameReader,
    timeoutMs: number,
    signal: AbortSignal,
  ): Promise<SwitchOutcome> {
    // Where to switch now, or `null` to wait for more of the old connection.
    const decide = (): SwitchOutcome | null => {
      const delivered = this.delivered;
      if (delivered === null) return null;
      if (delivered.token !== position.token) return "unusable";
      if (delivered.seq < position.seq || !this.complete) return null;
      const past = delivered.seq > position.seq;
      this.switchTo(next, past);
      return past ? "past" : "at";
    };
    if (signal.aborted) return Promise.resolve("unusable");
    const now = decide();
    if (now !== null) return Promise.resolve(now);
    return new Promise((resolve) => {
      const finish = (value: SwitchOutcome): void => {
        clearTimeout(timer);
        this.waiters.delete(check);
        signal.removeEventListener("abort", onAbort);
        resolve(value);
      };
      // Runs as each frame is handed over, before the next one is read.
      const check = (): void => {
        const outcome = decide();
        if (outcome !== null) finish(outcome);
      };
      const onAbort = (): void => finish("unusable");
      const timer = setTimeout(() => finish("behind"), timeoutMs);
      this.waiters.add(check);
      signal.addEventListener("abort", onAbort, { once: true });
    });
  }

  // Continue from `next` after the frames handed over so far; closes the old connection's
  // body. Past the replacement's joining position, its frames through the last one handed
  // over restate what the old connection delivered, its connect snapshot included.
  private switchTo(next: SseFrameReader, past: boolean): void {
    this.source.cancel();
    this.source = next;
    this.generation += 1;
    this.skipThrough = this.delivered;
    this.restatedThrough = past ? this.delivered : null;
  }

  private async pull(controller: ReadableStreamDefaultController<Uint8Array>): Promise<void> {
    for (;;) {
      const generation = this.generation;
      let frame: SseFrame | null;
      try {
        // eslint-disable-next-line no-await-in-loop
        frame = await this.source.next();
      } catch (error) {
        // The old connection fails when a switch cancels it; read the new one.
        if (generation !== this.generation) continue;
        controller.error(error);
        return;
      }
      // A frame or end from a connection already switched away from.
      if (generation !== this.generation) continue;
      if (frame === null) {
        controller.close();
        return;
      }
      const position = parseStreamPosition(frame.id);
      const restated = this.restatedThrough;
      if (restated !== null) {
        // Everything up to and including the replacement's frame there was handed over.
        if (position === null || position.seq < restated.seq) continue;
        this.restatedThrough = null;
        if (position.seq === restated.seq) continue;
      }
      if (position !== null) {
        // Already handed over from the old connection.
        if (this.skipThrough !== null && deliveredThrough(this.skipThrough, position)) continue;
        this.delivered = position;
        this.joinedSeq ??= position.seq;
        // Frames at the first position are the ready frame and any replay; later ones are one event each.
        this.complete = position.seq > this.joinedSeq;
      } else if (this.delivered !== null) {
        this.complete = true;
      }
      for (const check of [...this.waiters]) check();
      controller.enqueue(this.encoder.encode(`${frame.text}\n`));
      return;
    }
  }
}
