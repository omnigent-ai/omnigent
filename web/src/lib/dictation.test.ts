import { describe, expect, it, vi } from "vitest";
import { DictationSession, parseDictationEvent } from "./dictation";

describe("parseDictationEvent", () => {
  it("parses the transcript event shapes", () => {
    expect(parseDictationEvent('{"type":"ready"}')).toEqual({ type: "ready" });
    expect(parseDictationEvent('{"type":"partial","text":"hel"}')).toEqual({
      type: "partial",
      text: "hel",
    });
    expect(parseDictationEvent('{"type":"final","text":"hello."}')).toEqual({
      type: "final",
      text: "hello.",
    });
    expect(parseDictationEvent('{"type":"stopped","text":""}')).toEqual({
      type: "stopped",
      text: "",
    });
    expect(parseDictationEvent('{"type":"error","message":"boom"}')).toEqual({
      type: "error",
      message: "boom",
    });
  });

  it("returns null for malformed or unknown frames", () => {
    expect(parseDictationEvent("not json")).toBeNull();
    expect(parseDictationEvent("42")).toBeNull();
    expect(parseDictationEvent("null")).toBeNull();
    expect(parseDictationEvent('{"type":"future-thing"}')).toBeNull();
    // Known types with a missing/mistyped payload are dropped, not crashed on.
    expect(parseDictationEvent('{"type":"partial"}')).toBeNull();
    expect(parseDictationEvent('{"type":"partial","text":7}')).toBeNull();
    expect(parseDictationEvent('{"type":"error"}')).toBeNull();
  });
});

describe("DictationSession.stop", () => {
  it.each(["close", "timeout", "error", "worklet timeout", "empty tail"])(
    "distinguishes %s from a missing final response",
    async (outcome) => {
      vi.useFakeTimers();
      try {
        const socket = {
          readyState: WebSocket.OPEN,
          send: vi.fn(),
          close: vi.fn(),
          onclose: vi.fn(),
          onmessage: vi.fn(),
        };
        const port = { postMessage: vi.fn(), onmessage: vi.fn() };
        // Supply the connected transports directly, without opening a microphone in jsdom.
        const session: DictationSession = Reflect.construct(DictationSession, [
          { onError: vi.fn() },
          socket,
          { getTracks: () => [] },
          { close: vi.fn() },
          { port },
        ]);
        const result = session.stop();
        if (outcome !== "worklet timeout") {
          port.onmessage({ data: null });
          await Promise.resolve();
          expect(socket.send).toHaveBeenCalledWith(JSON.stringify({ type: "stop" }));
        }
        if (outcome === "close") socket.onclose();
        if (outcome === "error")
          socket.onmessage({ data: JSON.stringify({ type: "error", message: "failed" }) });
        if (outcome === "empty tail")
          socket.onmessage({ data: JSON.stringify({ type: "stopped", text: "" }) });
        if (outcome.includes("timeout")) await vi.runAllTimersAsync();
        expect(await result).toBe(outcome === "empty tail" ? "" : null);
        expect(socket.close).toHaveBeenCalledOnce();
      } finally {
        vi.useRealTimers();
      }
    },
  );
});
