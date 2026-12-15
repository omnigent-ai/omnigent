// Stream positions, SSE frame reading and the splice a planned stream handoff relies on.
import { describe, expect, it, vi } from "vitest";
import {
  SpliceableSseBody,
  SseFrameReader,
  deliveredThrough,
  parseStreamPosition,
} from "./streamHandoff";

/** A body the test pushes raw text chunks into. */
function pushable(): {
  body: ReadableStream<Uint8Array>;
  push: (text: string) => void;
  close: () => void;
  error: (err: Error) => void;
} {
  let ctrl!: ReadableStreamDefaultController<Uint8Array>;
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      ctrl = c;
    },
  });
  return {
    body,
    push: (text) => ctrl.enqueue(encoder.encode(text)),
    close: () => ctrl.close(),
    error: (err) => ctrl.error(err),
  };
}

function frame(event: string, data: Record<string, unknown>, id?: string): string {
  return `event: ${event}\n${id === undefined ? "" : `id: ${id}\n`}data: ${JSON.stringify(data)}\n\n`;
}

/** Read everything the spliced body hands the parser, as text. */
async function readAll(body: ReadableStream<Uint8Array>): Promise<string> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let text = "";
  for (;;) {
    // eslint-disable-next-line no-await-in-loop
    const { done, value } = await reader.read();
    if (done) return text;
    text += decoder.decode(value, { stream: true });
  }
}

/** Read one chunk (one frame) from a reader the test keeps. */
async function readFrame(reader: ReadableStreamDefaultReader<Uint8Array>): Promise<string> {
  const { done, value } = await reader.read();
  if (done) throw new Error("body ended");
  return new TextDecoder().decode(value);
}

/** Every frame `reader` hands over until its body ends, as text. */
async function readRest(reader: ReadableStreamDefaultReader<Uint8Array>): Promise<string[]> {
  const frames: string[] = [];
  for (;;) {
    // eslint-disable-next-line no-await-in-loop
    const { done, value } = await reader.read();
    if (done) return frames;
    frames.push(new TextDecoder().decode(value));
  }
}

/** A replacement that joined at `t-<seq>`, its ready frame already read. */
async function joinedAt(seq: number) {
  const replacement = pushable();
  const next = new SseFrameReader(replacement.body);
  replacement.push(frame("session.heartbeat", {}, `t-${seq}`));
  expect((await next.next())?.id).toBe(`t-${seq}`);
  return { replacement, next };
}

/** The replacement's frames after its ready one: replay, connect snapshot, later events. */
function sendJoinedStream(replacement: ReturnType<typeof pushable>, seq: number): void {
  replacement.push(frame("response.created", { replay: true }, `t-${seq}`));
  replacement.push(frame("session.resource.created", { snapshot: true }));
  replacement.push(frame("e", { n: seq + 1 }, `t-${seq + 1}`));
  replacement.push(frame("e", { n: seq + 2 }, `t-${seq + 2}`));
  replacement.close();
}

describe("parseStreamPosition", () => {
  it("parses <token>-<seq> and rejects anything else", () => {
    expect(parseStreamPosition("9f86d081884c7d65-42")).toEqual({
      token: "9f86d081884c7d65",
      seq: 42,
    });
    expect(parseStreamPosition("a-b-0")).toEqual({ token: "a-b", seq: 0 });
    for (const id of [null, "", "42", "-4", "tok-", "tok-1.5", "tok-x", "tok-99999999999999999"]) {
      expect(parseStreamPosition(id)).toBeNull();
    }
  });

  it("compares positions only within one token", () => {
    const at = (seq: number, token = "t") => ({ token, seq });
    expect(deliveredThrough(at(5), at(5))).toBe(true);
    expect(deliveredThrough(at(6), at(5))).toBe(true);
    expect(deliveredThrough(at(4), at(5))).toBe(false);
    expect(deliveredThrough(at(9, "other"), at(5))).toBe(false);
    expect(deliveredThrough(null, at(0))).toBe(false);
  });
});

describe("SseFrameReader", () => {
  it("reassembles frames split across chunks and reads each frame's id", async () => {
    const source = pushable();
    const reader = new SseFrameReader(source.body);
    const text = frame("session.status", { s: 1 }, "t-3") + frame("session.heartbeat", {});
    source.push(text.slice(0, 7));
    source.push(text.slice(7, 31));
    source.push(text.slice(31));
    source.close();
    expect(await reader.next()).toEqual({
      text: 'event: session.status\nid: t-3\ndata: {"s":1}\n',
      id: "t-3",
    });
    expect(await reader.next()).toEqual({
      text: "event: session.heartbeat\ndata: {}\n",
      id: null,
    });
    expect(await reader.next()).toBeNull();
  });

  it("searches a large frame split across many chunks for newlines once, not once per chunk", async () => {
    const source = pushable();
    const reader = new SseFrameReader(source.body);
    const payload = "x".repeat(1024 * 1024);
    const text = frame("response.output_text.delta", { delta: payload }, "t-1");
    const chunk = 4096;
    for (let at = 0; at < text.length; at += chunk) source.push(text.slice(at, at + chunk));
    let searched = 0;
    const indexOf = String.prototype.indexOf;
    const spy = vi.spyOn(String.prototype, "indexOf").mockImplementation(function (
      this: string,
      search: string,
      from?: number,
    ) {
      if (search === "\n") searched += this.length - (from ?? 0);
      return indexOf.call(this, search, from);
    });
    try {
      const got = await reader.next();
      expect(got?.id).toBe("t-1");
      expect(got?.text).toBe(text.slice(0, -1));
    } finally {
      spy.mockRestore();
    }
    // Searching the unfinished line again for each of its ~256 chunks would cover ~128 MiB.
    expect(searched).toBeLessThan(2 * text.length);
  });

  it("accepts CRLF line endings and drops a trailing partial frame", async () => {
    const source = pushable();
    const reader = new SseFrameReader(source.body);
    source.push("event: x\r\nid: t-1\r\ndata: {}\r\n\r\nevent: partial\ndata: {");
    source.close();
    expect((await reader.next())?.id).toBe("t-1");
    expect(await reader.next()).toBeNull();
  });

  it("reads a frame's id as an SSE parser does: the last field wins, one with NUL is ignored", async () => {
    const source = pushable();
    const reader = new SseFrameReader(source.body);
    source.push("event: x\nid: t-1\nid: t-2\ndata: {}\n\n");
    source.push("event: y\nid: t-3\nid: t-\u00004\ndata: {}\n\n");
    source.close();
    expect((await reader.next())?.id).toBe("t-2");
    expect((await reader.next())?.id).toBe("t-3");
  });
});

describe("SpliceableSseBody", () => {
  it("hands over frames verbatim and tracks the last position", async () => {
    const source = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(source.body));
    const frames = [
      frame("session.heartbeat", {}, "t-0"),
      frame("session.changed_files.invalidated", {}),
      frame("session.status", { s: 1 }, "t-1"),
    ];
    for (const text of frames) source.push(text);
    source.close();
    expect(await readAll(splice.body)).toBe(frames.join(""));
    expect(splice.position).toEqual({ token: "t", seq: 1 });
  });

  it("switches right after the old connection hands over the joining position, before its next frame", async () => {
    const old = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(old.body));
    const reader = splice.body.getReader();
    old.push(frame("session.heartbeat", {}, "t-0"));
    expect(await readFrame(reader)).toBe(frame("session.heartbeat", {}, "t-0"));
    // The replacement joined at t-1, ahead of the old connection.
    const { replacement, next } = await joinedAt(1);
    const switched = splice.switchAt(
      { token: "t", seq: 1 },
      next,
      5_000,
      new AbortController().signal,
    );
    // The old connection sends the joining position and the next event in one chunk, then
    // starts a frame it never finishes.
    old.push(frame("e", { n: 1 }, "t-1") + frame("e", { n: 2 }, "t-2") + "event: e\nid: t-3\n");
    expect(await readFrame(reader)).toBe(frame("e", { n: 1 }, "t-1"));
    await expect(switched).resolves.toBe("at");
    sendJoinedStream(replacement, 1);
    // Everything after t-1 comes from the replacement, its connect snapshot first, as on a
    // stream that joined there; its replay at t-1 is dropped.
    expect(await readRest(reader)).toEqual([
      frame("session.resource.created", { snapshot: true }),
      frame("e", { n: 2 }, "t-2"),
      frame("e", { n: 3 }, "t-3"),
    ]);
    expect(splice.position).toEqual({ token: "t", seq: 3 });
  });

  it("switches at once when the old connection last handed over the joining position", async () => {
    const old = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(old.body));
    const reader = splice.body.getReader();
    old.push(frame("session.heartbeat", {}, "t-0"));
    old.push(frame("e", { n: 1 }, "t-1"));
    old.push(frame("session.heartbeat", {}));
    await readFrame(reader);
    await readFrame(reader);
    await readFrame(reader);
    const { replacement, next } = await joinedAt(1);
    await expect(
      splice.switchAt({ token: "t", seq: 1 }, next, 5_000, new AbortController().signal),
    ).resolves.toBe("at");
    // The switch closed the old connection's body, so nothing more is read from it.
    expect(() => old.push(frame("e", { n: 2 }, "t-2"))).toThrow();
    sendJoinedStream(replacement, 1);
    expect(await readRest(reader)).toEqual([
      frame("session.resource.created", { snapshot: true }),
      frame("e", { n: 2 }, "t-2"),
      frame("e", { n: 3 }, "t-3"),
    ]);
  });

  it("switches where the old connection stands past the joining position, dropping the replacement's frames through there", async () => {
    const old = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(old.body));
    const reader = splice.body.getReader();
    old.push(frame("session.heartbeat", {}, "t-0"));
    old.push(frame("e", { n: 1 }, "t-1"));
    old.push(frame("e", { n: 2 }, "t-2"));
    await readFrame(reader);
    await readFrame(reader);
    await readFrame(reader);
    // The replacement joined at t-1; the old connection is already at t-2.
    const { replacement, next } = await joinedAt(1);
    await expect(
      splice.switchAt({ token: "t", seq: 1 }, next, 5_000, new AbortController().signal),
    ).resolves.toBe("past");
    sendJoinedStream(replacement, 1);
    // Its replay, its connect snapshot (which may predate t-2) and t-2 itself are dropped.
    expect(await readRest(reader)).toEqual([frame("e", { n: 3 }, "t-3")]);
    expect(splice.position).toEqual({ token: "t", seq: 3 });
  });

  it("waits for the old connection's frames at its own joining position before switching there", async () => {
    const old = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(old.body));
    const reader = splice.body.getReader();
    // Only the old connection's ready frame has arrived; its in-flight replay shares t-0.
    old.push(frame("session.heartbeat", {}, "t-0"));
    await readFrame(reader);
    const { replacement, next } = await joinedAt(0);
    const switched = splice.switchAt(
      { token: "t", seq: 0 },
      next,
      5_000,
      new AbortController().signal,
    );
    old.push(frame("response.created", { replay: "old" }, "t-0"));
    expect(await readFrame(reader)).toBe(frame("response.created", { replay: "old" }, "t-0"));
    // A later frame, its connect snapshot, completes t-0: then it switches.
    old.push(frame("session.resource.created", { snapshot: "old" }));
    expect(await readFrame(reader)).toBe(frame("session.resource.created", { snapshot: "old" }));
    await expect(switched).resolves.toBe("at");
    sendJoinedStream(replacement, 0);
    expect(await readRest(reader)).toEqual([
      frame("session.resource.created", { snapshot: true }),
      frame("e", { n: 1 }, "t-1"),
      frame("e", { n: 2 }, "t-2"),
    ]);
  });

  it("stays on the old connection on another topic, short of the joining position or aborted", async () => {
    const old = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(old.body));
    const reader = splice.body.getReader();
    old.push(frame("session.heartbeat", {}, "t-0"));
    old.push(frame("e", {}, "t-1"));
    await readFrame(reader);
    await readFrame(reader);
    const unused = () => new SseFrameReader(pushable().body);
    const live = new AbortController().signal;
    expect(await splice.switchAt({ token: "other", seq: 1 }, unused(), 5_000, live)).toBe(
      "unusable",
    );
    // Never got there: it handed over nothing the replacement holds.
    expect(await splice.switchAt({ token: "t", seq: 9 }, unused(), 10, live)).toBe("behind");
    const aborted = new AbortController();
    aborted.abort();
    expect(await splice.switchAt({ token: "t", seq: 1 }, unused(), 5_000, aborted.signal)).toBe(
      "unusable",
    );
    const later = new AbortController();
    const waiting = splice.switchAt({ token: "t", seq: 2 }, unused(), 5_000, later.signal);
    later.abort();
    await expect(waiting).resolves.toBe("unusable");
    // None of them switched, later either.
    old.push(frame("e", {}, "t-2"));
    expect(await readFrame(reader)).toBe(frame("e", {}, "t-2"));
    expect(splice.position).toEqual({ token: "t", seq: 2 });
  });

  it("ignores the old connection's late error and ends with the replacement", async () => {
    const old = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(old.body));
    old.push(frame("session.heartbeat", {}, "t-0"));
    old.push(frame("session.heartbeat", {}));
    const reader = splice.body.getReader();
    await readFrame(reader);
    await readFrame(reader);
    const replacement = pushable();
    const next = new SseFrameReader(replacement.body);
    replacement.push(frame("session.heartbeat", {}, "t-0"));
    await next.next();
    // A read of the old connection is pending when the switch cancels it.
    const pending = reader.read();
    await expect(
      splice.switchAt({ token: "t", seq: 0 }, next, 5_000, new AbortController().signal),
    ).resolves.toBe("at");
    replacement.push(frame("e", { n: 1 }, "t-1"));
    const { value } = await pending;
    expect(new TextDecoder().decode(value)).toBe(frame("e", { n: 1 }, "t-1"));
    replacement.error(new Error("replacement dropped"));
    await expect(reader.read()).rejects.toThrow("replacement dropped");
  });
});
