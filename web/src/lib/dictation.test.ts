// Tests for the dictation socket protocol parsing and DictationSession abort
// cleanup. Full audio streaming runs in Playwright e2e tests against the
// server's fake engine.

import { afterEach, describe, expect, it, vi } from "vitest";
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

describe("DictationSession.start abort cleanup", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function stubMediaStream() {
    const stopTrack = vi.fn();
    const mediaStream = { getTracks: () => [{ stop: stopTrack }] } as unknown as MediaStream;
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia: vi.fn().mockResolvedValue(mediaStream) },
    });
    return { stopTrack };
  }

  function stubFakeWebSocket() {
    const wsClose = vi.fn();
    let createdWs: {
      onmessage: ((ev: MessageEvent) => void) | null;
      onerror: (() => void) | null;
      onclose: ((ev: CloseEvent) => void) | null;
      close: typeof wsClose;
    } | null = null;
    class FakeWs extends EventTarget {
      static OPEN = 1;
      readyState = 1;
      binaryType = "";
      onmessage: ((ev: MessageEvent) => void) | null = null;
      onerror: (() => void) | null = null;
      onclose: ((ev: CloseEvent) => void) | null = null;
      close = wsClose;
    }
    const MockWebSocket = Object.assign(
      function MockWebSocket() {
        const instance = new FakeWs();
        createdWs = instance;
        return instance;
      },
      { OPEN: 1 },
    );
    vi.stubGlobal("WebSocket", MockWebSocket);
    return { wsClose, getCreatedWs: () => createdWs };
  }

  it("aborts during waitForReady and cleans up mediaStream and WebSocket", async () => {
    const { stopTrack } = stubMediaStream();
    const { wsClose, getCreatedWs } = stubFakeWebSocket();

    const controller = new AbortController();
    const startPromise = DictationSession.start(
      { onPartial: vi.fn(), onFinal: vi.fn(), onError: vi.fn() },
      controller.signal,
    );

    await vi.waitFor(() => expect(getCreatedWs()).not.toBeNull());
    controller.abort();

    await expect(startPromise).rejects.toMatchObject({ name: "AbortError" });
    expect(stopTrack).toHaveBeenCalledOnce();
    expect(wsClose).toHaveBeenCalledOnce();
  });

  it("aborts after audioWorklet.addModule and closes AudioContext, mediaStream, and WebSocket", async () => {
    const { stopTrack } = stubMediaStream();
    const { wsClose, getCreatedWs } = stubFakeWebSocket();
    vi.stubGlobal(
      "URL",
      class extends URL {
        static override createObjectURL = () => "blob:worklet-test";
      },
    );

    let resolveAddModule!: () => void;
    const audioClose = vi.fn().mockResolvedValue(undefined);
    class FakeAudioContext {
      state = "running";
      audioWorklet = {
        addModule: vi.fn(
          () =>
            new Promise<void>((resolve) => {
              resolveAddModule = resolve;
            }),
        ),
      };
      close = audioClose;
    }
    vi.stubGlobal("AudioContext", FakeAudioContext);

    const controller = new AbortController();
    const startPromise = DictationSession.start(
      { onPartial: vi.fn(), onFinal: vi.fn(), onError: vi.fn() },
      controller.signal,
    );

    await vi.waitFor(() => expect(getCreatedWs()?.onmessage).toBeTypeOf("function"));
    getCreatedWs()!.onmessage!(new MessageEvent("message", { data: '{"type":"ready"}' }));
    await vi.waitFor(() => expect(resolveAddModule).toBeTypeOf("function"));

    controller.abort();
    resolveAddModule();

    await expect(startPromise).rejects.toMatchObject({ name: "AbortError" });
    expect(stopTrack).toHaveBeenCalledOnce();
    expect(audioClose).toHaveBeenCalledOnce();
    expect(wsClose).toHaveBeenCalledOnce();
  });
});
