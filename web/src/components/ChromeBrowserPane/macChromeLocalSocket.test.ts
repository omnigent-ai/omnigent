// Guards the pane's WebSocket-shaped transport to this Mac's Chrome: the port Electron main hands
// over, what it carries each way, and how it closes. The ports are real MessageChannels; main's
// end and the desktop bridge are the fakes.

import { afterEach, describe, expect, it, vi } from "vitest";
import type { MacChromeViewerBridge } from "@/lib/macChrome";
import {
  MAC_CHROME_CLOSE_FAILED,
  MAC_CHROME_CLOSE_SETTING_UP,
  MacChromeLocalSocket,
} from "./macChromeLocalSocket";

const PORT_MESSAGE = "omnigent:mac-chrome-viewer-port";

/** The page end of a viewer port, as the preload re-posts it; `main` is Electron main's end. */
function handOverPort(attachId: string): MessagePort {
  const { port1: page, port2: main } = new MessageChannel();
  window.dispatchEvent(
    new MessageEvent("message", {
      source: window,
      data: { type: PORT_MESSAGE, attachId },
      ports: [page],
    }),
  );
  return main;
}

function bridge(attach: MacChromeViewerBridge["attachViewer"]): MacChromeViewerBridge {
  const reply = vi.fn(async () => ({ status: "ok" }));
  return {
    version: 1,
    deviceId: vi.fn(async () => "mac-this"),
    consent: vi.fn(async () => null),
    agent: vi.fn(),
    attachViewer: attach,
    signInStatus: reply,
    signIn: reply,
    cancelSignIn: reply,
    previewCopySignIns: reply,
    copySignIns: reply,
    resetBrowser: reply,
  };
}

function nextEvent<T extends Event>(socket: MacChromeLocalSocket, type: "message" | "close") {
  return new Promise<T>((resolve) => {
    socket.addEventListener(type as "message", (event) => resolve(event as unknown as T));
  });
}

const opened: MessagePort[] = [];
afterEach(() => {
  for (const port of opened.splice(0)) port.close();
});

describe("MacChromeLocalSocket", () => {
  it("carries the viewer's text and frames, and sends the pane's messages", async () => {
    let main: MessagePort | null = null;
    const socket = new MacChromeLocalSocket(
      "conv_1",
      bridge(async (sessionId) => {
        expect(sessionId).toBe("conv_1");
        // Main posts the port right after it answers.
        setTimeout(() => {
          main = handOverPort("a1");
          opened.push(main);
        });
        return { status: "ok", attachId: "a1" };
      }),
    );
    expect(socket.readyState).toBe(0);
    await vi.waitFor(() => expect(socket.readyState).toBe(1));

    const text = nextEvent<MessageEvent>(socket, "message");
    main!.postMessage(JSON.stringify({ type: "ready" }));
    expect((await text).data).toBe('{"type":"ready"}');

    const frame = nextEvent<MessageEvent>(socket, "message");
    main!.postMessage(new Uint8Array([1, 2, 3]).buffer);
    expect(new Uint8Array((await frame).data as ArrayBuffer)).toEqual(new Uint8Array([1, 2, 3]));

    const received = new Promise<unknown>((resolve) => {
      main!.onmessage = (event) => resolve(event.data);
    });
    socket.send('{"type":"frame_ack","seq":1}');
    expect(await received).toBe('{"type":"frame_ack","seq":1}');
  });

  it("closes with the code Electron main gives", async () => {
    let main: MessagePort | null = null;
    const socket = new MacChromeLocalSocket(
      "conv_1",
      bridge(async () => {
        main = handOverPort("a2");
        opened.push(main);
        return { status: "ok", attachId: "a2" };
      }),
    );
    await vi.waitFor(() => expect(socket.readyState).toBe(1));
    const closed = nextEvent<CloseEvent>(socket, "close");
    main!.postMessage({ macChromeClose: true, code: 1011, reason: "Mac Chrome exited" });
    const event = await closed;
    expect([event.code, event.reason]).toEqual([1011, "Mac Chrome exited"]);
    expect(socket.readyState).toBe(3);
  });

  it("says setting up while the sign-in window is open", async () => {
    const socket = new MacChromeLocalSocket(
      "conv_1",
      bridge(async () => ({ status: "setting_up" })),
    );
    expect((await nextEvent<CloseEvent>(socket, "close")).code).toBe(MAC_CHROME_CLOSE_SETTING_UP);
  });

  it("fails with main's reason when Chrome can't start", async () => {
    const socket = new MacChromeLocalSocket(
      "conv_1",
      bridge(async () => ({ status: "error", error: "Google Chrome isn't installed" })),
    );
    const event = await nextEvent<CloseEvent>(socket, "close");
    expect([event.code, event.reason]).toEqual([
      MAC_CHROME_CLOSE_FAILED,
      "Google Chrome isn't installed",
    ]);
  });

  it("closes a port that arrives too late, once it stopped waiting or the pane closed", async () => {
    // Main's end hears the close, which is what tears that viewer down there.
    const peerCloses = (main: MessagePort) =>
      new Promise<void>((resolve) => {
        main.addEventListener("close", () => resolve());
        main.start();
      });
    vi.useFakeTimers();
    try {
      const waited = new MacChromeLocalSocket(
        "conv_1",
        bridge(async () => ({ status: "ok", attachId: "late" })),
      );
      const closed = nextEvent<CloseEvent>(waited, "close");
      await vi.advanceTimersByTimeAsync(5_000);
      expect((await closed).code).toBe(MAC_CHROME_CLOSE_FAILED);
    } finally {
      vi.useRealTimers();
    }
    const afterWait = handOverPort("late");
    opened.push(afterWait);
    await peerCloses(afterWait);

    let release: (() => void) | null = null;
    const socket = new MacChromeLocalSocket(
      "conv_1",
      bridge(
        () =>
          new Promise((resolve) => {
            release = () => resolve({ status: "ok", attachId: "a3" });
          }),
      ),
    );
    await vi.waitFor(() => expect(release).not.toBeNull());
    socket.close();
    const afterClose = handOverPort("a3");
    opened.push(afterClose);
    release!();
    await peerCloses(afterClose);
    expect(socket.readyState).toBe(3);
  });
});
