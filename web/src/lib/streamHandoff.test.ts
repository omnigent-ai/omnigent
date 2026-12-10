// Stream positions, SSE frame reading and the splice a planned stream handoff relies on.
import { describe, expect, it } from "vitest";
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

  it("switches at a frame boundary, dropping what the old connection already handed over", async () => {
    const old = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(old.body));
    const reader = splice.body.getReader();
    old.push(frame("session.heartbeat", {}, "t-0"));
    old.push(frame("e", { n: 1 }, "t-1"));
    expect(await readFrame(reader)).toBe(frame("session.heartbeat", {}, "t-0"));
    expect(await readFrame(reader)).toBe(frame("e", { n: 1 }, "t-1"));

    // The replacement joined at t-1; the handoff already read its ready frame.
    const replacement = pushable();
    const next = new SseFrameReader(replacement.body);
    replacement.push(frame("session.heartbeat", {}, "t-1"));
    expect((await next.next())?.id).toBe("t-1");
    // The old connection delivers one more event, which the replacement also has,
    // and starts a frame it never finishes.
    old.push(frame("e", { n: 2 }, "t-2"));
    expect(await readFrame(reader)).toBe(frame("e", { n: 2 }, "t-2"));
    old.push("event: e\nid: t-3\n");
    splice.switchTo(next);

    replacement.push(frame("response.created", { replay: true }, "t-1"));
    replacement.push(frame("session.child_session.updated", { child: "c" }));
    replacement.push(frame("e", { n: 2 }, "t-2"));
    replacement.push(frame("e", { n: 3 }, "t-3"));
    replacement.close();
    const after: string[] = [];
    for (;;) {
      // eslint-disable-next-line no-await-in-loop
      const { done, value } = await reader.read();
      if (done) break;
      after.push(new TextDecoder().decode(value));
    }
    // The replay and the event already handed over are dropped; the unpositioned
    // snapshot frame and the next event pass once.
    expect(after).toEqual([
      frame("session.child_session.updated", { child: "c" }),
      frame("e", { n: 3 }, "t-3"),
    ]);
    expect(splice.position).toEqual({ token: "t", seq: 3 });
  });

  it("ignores the old connection's late error and ends with the replacement", async () => {
    const old = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(old.body));
    old.push(frame("session.heartbeat", {}, "t-0"));
    const reader = splice.body.getReader();
    await readFrame(reader);
    const replacement = pushable();
    const next = new SseFrameReader(replacement.body);
    replacement.push(frame("session.heartbeat", {}, "t-0"));
    await next.next();
    // A read of the old connection is pending when the switch cancels it.
    const pending = reader.read();
    splice.switchTo(next);
    replacement.push(frame("e", { n: 1 }, "t-1"));
    const { value } = await pending;
    expect(new TextDecoder().decode(value)).toBe(frame("e", { n: 1 }, "t-1"));
    replacement.error(new Error("replacement dropped"));
    await expect(reader.read()).rejects.toThrow("replacement dropped");
  });

  it("reports whether the old connection reached a position within the deadline", async () => {
    const old = pushable();
    const splice = new SpliceableSseBody(new SseFrameReader(old.body));
    const reader = splice.body.getReader();
    old.push(frame("session.heartbeat", {}, "t-0"));
    await readFrame(reader);
    const waiting = splice.reached({ token: "t", seq: 2 }, 5_000, new AbortController().signal);
    old.push(frame("e", {}, "t-1"));
    await readFrame(reader);
    old.push(frame("e", {}, "t-2"));
    await readFrame(reader);
    await expect(waiting).resolves.toBe(true);

    expect(await splice.reached({ token: "t", seq: 9 }, 10, new AbortController().signal)).toBe(
      false,
    );
    const aborted = new AbortController();
    aborted.abort();
    expect(await splice.reached({ token: "t", seq: 9 }, 5_000, aborted.signal)).toBe(false);
    expect(await splice.reached({ token: "other", seq: 0 }, 10, aborted.signal)).toBe(false);
  });
});
