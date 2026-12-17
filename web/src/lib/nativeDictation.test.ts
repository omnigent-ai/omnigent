// Tests for NativeDictationSession, the page side of the iOS app's on-device dictation bridge.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DictationBusyError } from "@/lib/dictation";
import type { NativeDictationEvent } from "@/lib/nativeBridge";
import {
  NativeDictationSession,
  NativeDictationUnavailableError,
  type NativeDictationSessionEvents,
} from "@/lib/nativeDictation";

/** The iOS shell's bridge as the page sees it, driven by the test. */
function installShell() {
  const listeners = new Set<(event: NativeDictationEvent) => void>();
  const startDictation = vi.fn<(id: string, lang: string) => void>();
  const shell = {
    kind: "ios",
    startDictation,
    stopDictation: vi.fn<(id: string) => void>(),
    cancelDictation: vi.fn<(id: string) => void>(),
    onDictation: (listener: (event: NativeDictationEvent) => void) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    emit(event: Omit<NativeDictationEvent, "id">, id = startDictation.mock.lastCall?.[0]) {
      for (const listener of [...listeners]) listener({ id: id ?? "", ...event });
    },
  };
  vi.stubGlobal("omnigentNative", shell);
  return shell;
}

function sessionEvents(): NativeDictationSessionEvents {
  return { onPartial: vi.fn(), onFinal: vi.fn(), onError: vi.fn(), onEnded: vi.fn() };
}

let shell: ReturnType<typeof installShell>;

beforeEach(() => {
  shell = installShell();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("NativeDictationSession", () => {
  it("starts once the shell listens and delivers only its own take's results", async () => {
    const events = sessionEvents();
    const starting = NativeDictationSession.start(events, "en-US");
    expect(shell.startDictation).toHaveBeenCalledWith(expect.any(String), "en-US");
    shell.emit({ type: "started" });
    await starting;

    shell.emit({ type: "partial", text: "other take" }, "another-id");
    shell.emit({ type: "partial", text: "hello wor" });
    shell.emit({ type: "final", text: "hello world" });
    expect(events.onPartial).toHaveBeenCalledTimes(1);
    expect(events.onPartial).toHaveBeenCalledWith("hello wor");
    expect(events.onFinal).toHaveBeenCalledWith("hello world");
  });

  it.each([
    ["unsupported", NativeDictationUnavailableError],
    ["busy", DictationBusyError],
  ] as const)("rejects a %s start with %o", async (code, errorType) => {
    const starting = NativeDictationSession.start(sessionEvents(), "en-US");
    shell.emit({ type: "error", code });
    await expect(starting).rejects.toBeInstanceOf(errorType);
  });

  it("stop resolves after the shell's last finals; a stop the shell makes ends the take", async () => {
    const events = sessionEvents();
    const starting = NativeDictationSession.start(events, "en-US");
    shell.emit({ type: "started" });
    const session = await starting;

    const stopping = session.stop();
    expect(shell.stopDictation).toHaveBeenCalledTimes(1);
    shell.emit({ type: "final", text: "last words" });
    shell.emit({ type: "stopped" });
    await expect(stopping).resolves.toBe("");
    expect(events.onFinal).toHaveBeenCalledWith("last words");
    expect(events.onEnded).not.toHaveBeenCalled();

    const next = sessionEvents();
    const restarting = NativeDictationSession.start(next, "en-US");
    shell.emit({ type: "started" });
    await restarting;
    shell.emit({ type: "stopped" });
    expect(next.onEnded).toHaveBeenCalledTimes(1);
  });

  it("reports an error during a stop before the stop settles", async () => {
    const events = sessionEvents();
    const starting = NativeDictationSession.start(events, "en-US");
    shell.emit({ type: "started" });
    const session = await starting;

    let settled = false;
    const stopping = session.stop().then((tail) => {
      settled = true;
      expect(events.onError).toHaveBeenCalledWith("failed");
      return tail;
    });
    shell.emit({ type: "error", code: "failed" });
    await expect(stopping).resolves.toBe("");
    expect(settled).toBe(true);
  });

  it("reports a stop the shell never finishes", async () => {
    vi.useFakeTimers();
    try {
      const events = sessionEvents();
      const starting = NativeDictationSession.start(events, "en-US");
      shell.emit({ type: "started" });
      const session = await starting;

      const stopping = session.stop();
      await vi.advanceTimersByTimeAsync(10_000);
      await expect(stopping).resolves.toBe("");
      expect(events.onError).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("cancel settles a pending stop", async () => {
    const starting = NativeDictationSession.start(sessionEvents(), "en-US");
    shell.emit({ type: "started" });
    const session = await starting;

    const stopping = session.stop();
    expect(session.stop()).toBe(stopping);
    session.cancel();
    await expect(stopping).resolves.toBe("");
    expect(shell.cancelDictation).toHaveBeenCalledTimes(1);
  });

  it("gives up on a start the shell never answers", async () => {
    vi.useFakeTimers();
    try {
      const starting = NativeDictationSession.start(sessionEvents(), "en-US");
      const rejected = expect(starting).rejects.toThrow();
      await vi.advanceTimersByTimeAsync(120_000);
      await rejected;
      expect(shell.cancelDictation).toHaveBeenCalledWith(shell.startDictation.mock.lastCall?.[0]);
    } finally {
      vi.useRealTimers();
    }
  });
});
