// Tests for ComposerMicButton — Web Speech API voice dictation plus the
// server-dictation fallback.
//
// Web Speech mode: the button toggles a SpeechRecognition session; final
// transcripts are emitted via onTranscript. It renders nothing when the
// browser has no SpeechRecognition constructor AND the server offers no
// dictation. Electron's Web Speech has no backend, so Electron uses server
// dictation or, on macOS, the macOS Dictation fallback (bridge mocked here).
//
// Server mode: when there is no SpeechRecognition constructor but the
// /v1/info capability probe reports dictation_available, the button drives a
// DictationSession instead (mocked here — the real transport needs a mic,
// an AudioWorklet, and a WebSocket; the full loop runs in the Playwright
// e2e test against the server's fake engine).

import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { ALT_KEY, ENTER_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { useApproveHotkey } from "@/hooks/useApproveHotkey";
import type { AnyBlock } from "@/lib/blocks";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import type { DictationSessionEvents } from "@/lib/dictation";
import { EmbeddedProvider } from "@/lib/embedded";
import { setEmbedRoot } from "@/lib/host";
import { isMacPlatform } from "@/lib/hotkeys";
import { AskUserQuestionForm } from "./blocks/AskUserQuestionForm";
import { useChatStore } from "@/store/chatStore";
import { useRef, useState } from "react";
import { useDictationInsert } from "@/hooks/useDictationInsert";
import { ComposerMicButton } from "./ComposerMicButton";

/** Hovers the mic button and returns the tooltip it opens. */
async function hoverMicTooltip(button: HTMLElement): Promise<HTMLElement> {
  fireEvent.pointerMove(button, { pointerType: "mouse" });
  return screen.findByRole("tooltip");
}

// Controllable DictationSession stand-in for the server-mode tests. The
// factory reads the mutable spies at call time, so each test installs its
// own behavior in beforeEach.
interface SessionStub {
  stop: () => Promise<string | null>;
  cancel: () => void;
}
let sessionStartMock: Mock<(events: DictationSessionEvents) => Promise<SessionStub>>;
let sessionStopMock: Mock<() => Promise<string | null>>;
let sessionCancelMock: Mock<() => void>;
let sessionEvents: DictationSessionEvents | null;

vi.mock("@/lib/dictation", () => {
  class DictationBusyError extends Error {}
  return {
    DictationBusyError,
    DictationSession: {
      start: (events: DictationSessionEvents) => sessionStartMock(events),
    },
  };
});

// Spy on the toast so tests can assert a failure is actually surfaced to the
// user, not just tucked into the button tooltip.
const showToastMock = vi.fn();
vi.mock("@/components/ui/toast", () => ({ showToast: (msg: unknown) => showToastMock(msg) }));

function installDictationSession() {
  sessionEvents = null;
  sessionStopMock = vi.fn(async () => "");
  sessionCancelMock = vi.fn();
  sessionStartMock = vi.fn(async (events: DictationSessionEvents) => {
    sessionEvents = events;
    return { stop: sessionStopMock, cancel: sessionCancelMock };
  });
}

/** Captured event handlers keyed by event type, fed by the fake recognition. */
let handlers: Record<string, (event: unknown) => void>;
let constructSpy: Mock<() => void>;
let startSpy: ReturnType<typeof vi.fn>;
let stopSpy: ReturnType<typeof vi.fn>;
let recognitionLang: string | undefined;
/** Original navigator.mediaDevices descriptor, restored after each test. */
let originalMediaDevices: PropertyDescriptor | undefined;
/** Original navigator.language descriptor, restored after each test. */
let originalLanguage: PropertyDescriptor | undefined;

function installSpeechRecognition() {
  handlers = {};
  constructSpy = vi.fn<() => void>();
  startSpy = vi.fn();
  stopSpy = vi.fn();
  recognitionLang = undefined;
  // A class (not an arrow fn) so `new Ctor()` is constructable — the component
  // does `new Ctor()` in its mount effect.
  class FakeRecognition {
    constructor() {
      constructSpy();
    }
    private language = "en-US";
    get lang() {
      return this.language;
    }
    set lang(value: string) {
      this.language = value;
      recognitionLang = value;
    }
    continuous = false;
    interimResults = false;
    start = startSpy;
    stop = stopSpy;
    addEventListener(type: string, handler: (event: unknown) => void) {
      handlers[type] = handler;
    }
    removeEventListener() {}
  }
  vi.stubGlobal("SpeechRecognition", FakeRecognition);
}

/** Build a SpeechRecognition `result` event carrying one final transcript. */
function resultEvent(transcript: string) {
  return {
    resultIndex: 0,
    results: { length: 1, 0: { length: 1, isFinal: true, 0: { transcript } } },
  };
}

beforeEach(() => {
  installSpeechRecognition();
  installDictationSession();
  // The visualizer's getUserMedia is best-effort; reject so no AudioContext
  // (unavailable in jsdom) is ever constructed. Capture the original descriptor
  // first so afterEach can restore it — otherwise this navigator stub leaks.
  originalMediaDevices = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
  originalLanguage = Object.getOwnPropertyDescriptor(navigator, "language");
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia: vi.fn().mockRejectedValue(new Error("no mic")) },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  // Restore navigator.mediaDevices so the stub never leaks to other test files.
  if (originalMediaDevices) {
    Object.defineProperty(navigator, "mediaDevices", originalMediaDevices);
  } else {
    delete (navigator as { mediaDevices?: unknown }).mediaDevices;
  }
  if (originalLanguage) {
    Object.defineProperty(navigator, "language", originalLanguage);
  } else {
    delete (navigator as { language?: unknown }).language;
  }
});

describe("ComposerMicButton", () => {
  it("renders nothing when the browser has no SpeechRecognition support", () => {
    vi.stubGlobal("SpeechRecognition", undefined);
    vi.stubGlobal("webkitSpeechRecognition", undefined);
    const { container } = render(<ComposerMicButton onTranscript={vi.fn()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders an idle, un-pressed dictation button when supported", () => {
    render(<ComposerMicButton onTranscript={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Voice dictation" });
    expect(button).toHaveAttribute("aria-pressed", "false");
  });

  it("allows a caller to override sizing without changing dictation state classes", () => {
    render(<ComposerMicButton className="size-8 md:size-7" onTranscript={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Voice dictation" });

    expect(button).toHaveClass("size-8", "md:size-7");
    expect(button).not.toHaveClass("size-9", "md:size-8");
    expect(button).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(button);
    act(() => handlers.start?.({}));

    expect(button).toHaveAttribute("aria-pressed", "true");
    expect(button).toHaveClass("bg-muted/60");
    expect(button).not.toHaveClass("focus-visible:text-destructive");
  });

  it("defaults Web Speech to the browser language", () => {
    Object.defineProperty(navigator, "language", { configurable: true, value: "ja-JP" });

    render(<ComposerMicButton onTranscript={vi.fn()} />);

    expect(recognitionLang).toBe("ja-JP");
  });

  it("prefers an explicit language over the browser language", () => {
    Object.defineProperty(navigator, "language", { configurable: true, value: "ja-JP" });

    render(<ComposerMicButton onTranscript={vi.fn()} lang="en-GB" />);

    expect(recognitionLang).toBe("en-GB");
  });

  it("falls back to en-US when the browser language is empty", () => {
    Object.defineProperty(navigator, "language", { configurable: true, value: "" });

    render(<ComposerMicButton onTranscript={vi.fn()} />);

    expect(recognitionLang).toBe("en-US");
  });

  it("starts recognition on click and reflects the recording state", () => {
    render(<ComposerMicButton onTranscript={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Voice dictation" });

    fireEvent.click(button);
    expect(startSpy).toHaveBeenCalledTimes(1);

    // The recognizer's "start" event flips the pressed state.
    act(() => handlers.start?.({}));
    expect(button).toHaveAttribute("aria-pressed", "true");
  });

  it("sends when the mic is clicked again while recording", async () => {
    const onVoiceSend = vi.fn();
    const onVoiceDiscard = vi.fn();
    render(
      <ComposerMicButton
        onTranscript={vi.fn()}
        enableHotkey
        onVoiceSend={onVoiceSend}
        onVoiceDiscard={onVoiceDiscard}
      />,
    );
    const button = screen.getByRole("button", { name: "Voice dictation" });

    fireEvent.click(button);
    act(() => handlers.start?.({}));
    const tooltip = await hoverMicTooltip(button);
    expect(tooltip).toHaveTextContent("Send dictation");
    expect(
      Array.from(tooltip.querySelectorAll('[data-slot="kbd"]'), (key) => key.textContent),
    ).toEqual([ENTER_KEY]);
    fireEvent.click(button);
    expect(stopSpy).toHaveBeenCalledTimes(1);
    expect(onVoiceSend).not.toHaveBeenCalled();
    // The final result lands before end, and the send waits for end.
    act(() => handlers.result?.(resultEvent("hello there")));
    act(() => handlers.end?.({}));
    expect(onVoiceSend).toHaveBeenCalledTimes(1);
    expect(onVoiceDiscard).not.toHaveBeenCalled();
  });

  it("delivers the trimmed final transcript via onTranscript", () => {
    const onTranscript = vi.fn();
    render(<ComposerMicButton onTranscript={onTranscript} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    act(() => handlers.result?.(resultEvent("  hello world  ")));
    expect(onTranscript).toHaveBeenCalledWith("hello world");
  });

  it("does not emit a transcript while the composer is disabled", () => {
    const onTranscript = vi.fn();
    render(<ComposerMicButton onTranscript={onTranscript} disabled />);
    // The button is disabled, but a late recognition result must still be
    // dropped by the disabled guard rather than reaching the callback.
    act(() => handlers.result?.(resultEvent("late words")));
    expect(onTranscript).not.toHaveBeenCalled();
  });

  it("surfaces a permission-denied error in the tooltip and a toast", async () => {
    render(
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} />
      </CapabilitiesContext.Provider>,
    );
    const button = screen.getByRole("button", { name: "Voice dictation" });

    act(() => handlers.error?.({ error: "not-allowed" }));
    const message = "Microphone access denied. Allow access and try again.";
    expect(await hoverMicTooltip(button)).toHaveTextContent(message);
    expect(showToastMock).toHaveBeenCalledWith(message);
    expect(sessionStartMock).not.toHaveBeenCalled();
  });

  it("ignores routine no-speech/aborted errors (no tooltip change, no toast)", async () => {
    render(<ComposerMicButton onTranscript={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Voice dictation" });

    act(() => handlers.error?.({ error: "no-speech" }));
    expect(await hoverMicTooltip(button)).toHaveTextContent("Voice dictation");
    expect(showToastMock).not.toHaveBeenCalled();
  });

  it("shows the dictation chord in its tooltip only while the hotkey is enabled", async () => {
    const { unmount } = render(<ComposerMicButton onTranscript={vi.fn()} enableHotkey />);
    const tooltip = await hoverMicTooltip(screen.getByRole("button", { name: "Voice dictation" }));
    const keys = Array.from(tooltip.querySelectorAll<HTMLElement>('[data-slot="kbd"]'));
    expect(keys.map((key) => key.textContent)).toEqual([MOD_KEY, ALT_KEY, "V"]);
    unmount();

    render(<ComposerMicButton onTranscript={vi.fn()} />);
    const plain = await hoverMicTooltip(screen.getByRole("button", { name: "Voice dictation" }));
    expect(plain.querySelector('[data-slot="kbd"]')).toBeNull();
  });

  it("snapshots via onVoiceStart when dictation begins", () => {
    const onVoiceStart = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceStart={onVoiceStart} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));

    act(() => handlers.start?.({}));
    expect(onVoiceStart).toHaveBeenCalledTimes(1);
  });

  it("Enter while listening stops dictation and sends (no discard)", () => {
    const onVoiceDiscard = vi.fn();
    const onVoiceSend = vi.fn();
    const onTranscript = vi.fn();
    render(
      <ComposerMicButton
        onTranscript={onTranscript}
        onVoiceDiscard={onVoiceDiscard}
        onVoiceSend={onVoiceSend}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    const e = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    act(() => {
      window.dispatchEvent(e);
    });

    expect(stopSpy).toHaveBeenCalledTimes(1);
    expect(onVoiceDiscard).not.toHaveBeenCalled();
    expect(e.defaultPrevented).toBe(true);
    act(() => handlers.result?.(resultEvent("  hello world  ")));
    expect(onVoiceSend).not.toHaveBeenCalled();
    act(() => handlers.end?.({}));
    expect(onTranscript).toHaveBeenCalledWith("hello world");
    expect(onVoiceSend).toHaveBeenCalledTimes(1);

    onTranscript.mockClear();
    act(() => handlers.result?.(resultEvent("late words")));
    expect(onTranscript).not.toHaveBeenCalled();
    expect(onVoiceSend).toHaveBeenCalledTimes(1);
  });

  it.each(["metaKey", "ctrlKey"])("%s+Enter while listening sends and stops", (modifier) => {
    const onVoiceSend = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceSend={onVoiceSend} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    const e = new KeyboardEvent("keydown", {
      key: "Enter",
      [modifier]: true,
      bubbles: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(e);
    });
    expect(stopSpy).toHaveBeenCalledTimes(1);
    expect(e.defaultPrevented).toBe(true);
    act(() => handlers.end?.({}));
    expect(onVoiceSend).toHaveBeenCalledTimes(1);
  });

  it("Enter during IME composition does not stop or send", () => {
    const onVoiceSend = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceSend={onVoiceSend} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    const composing = new KeyboardEvent("keydown", {
      key: "Enter",
      isComposing: true,
      bubbles: true,
      cancelable: true,
    });
    const processing = new KeyboardEvent("keydown", {
      key: "Enter",
      bubbles: true,
      cancelable: true,
    });
    Object.defineProperty(processing, "keyCode", { value: 229 });
    act(() => {
      window.dispatchEvent(composing);
      window.dispatchEvent(processing);
    });

    expect(stopSpy).not.toHaveBeenCalled();
    expect(onVoiceSend).not.toHaveBeenCalled();
    expect(composing.defaultPrevented).toBe(false);
    expect(processing.defaultPrevented).toBe(false);
  });

  it("Shift+Enter and Alt+Enter while listening insert a newline and do not send", () => {
    const onVoiceSend = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceSend={onVoiceSend} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    const shift = new KeyboardEvent("keydown", {
      key: "Enter",
      shiftKey: true,
      bubbles: true,
      cancelable: true,
    });
    const alt = new KeyboardEvent("keydown", {
      key: "Enter",
      altKey: true,
      bubbles: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(shift);
      window.dispatchEvent(alt);
    });
    expect(stopSpy).not.toHaveBeenCalled();
    expect(onVoiceSend).not.toHaveBeenCalled();
    expect(shift.defaultPrevented).toBe(false);
    expect(alt.defaultPrevented).toBe(false);
  });

  it("Esc while listening stops dictation and discards the text", () => {
    const onVoiceDiscard = vi.fn();
    const onVoiceSend = vi.fn();
    render(
      <ComposerMicButton
        onTranscript={vi.fn()}
        onVoiceDiscard={onVoiceDiscard}
        onVoiceSend={onVoiceSend}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    const e = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    act(() => {
      window.dispatchEvent(e);
    });

    expect(stopSpy).toHaveBeenCalledTimes(1);
    expect(onVoiceDiscard).toHaveBeenCalledTimes(1);
    expect(e.defaultPrevented).toBe(true);
    act(() => handlers.end?.({}));
    expect(onVoiceSend).not.toHaveBeenCalled();
  });

  it.each(["shiftKey", "altKey"])(
    "%s+Enter on the mic inserts a newline without clicking it",
    (modifier) => {
      const inputRef = { current: document.createElement("textarea") };
      const onVoiceSend = vi.fn();
      render(
        <ComposerMicButton inputRef={inputRef} onTranscript={vi.fn()} onVoiceSend={onVoiceSend} />,
      );
      const mic = screen.getByRole("button");
      fireEvent.click(mic);
      act(() => handlers.start?.({}));
      mic.focus();
      expect(fireEvent.keyDown(mic, { key: "Enter", [modifier]: true })).toBe(false);
      expect(inputRef.current.value).toBe("\n");
      expect(stopSpy).not.toHaveBeenCalled();
      expect(onVoiceSend).not.toHaveBeenCalled();
    },
  );

  it("does not submit earlier words when Web Speech fails while stopping", () => {
    const onVoiceSend = vi.fn();
    const onTranscript = vi.fn();
    render(<ComposerMicButton onVoiceSend={onVoiceSend} onTranscript={onTranscript} />);
    fireEvent.click(screen.getByRole("button"));
    act(() => handlers.start?.({}));
    act(() => handlers.result?.(resultEvent("earlier words")));
    fireEvent.keyDown(window, { key: "Enter" });
    act(() => handlers.error?.({ error: "network" }));
    act(() => handlers.end?.({}));
    expect(onTranscript).toHaveBeenCalledWith("earlier words");
    expect(onVoiceSend).not.toHaveBeenCalled();
  });

  it("Esc while listening discards dictation without declining a pending approval", () => {
    const { submitApproval } = useChatStore.getState();
    const submit = vi.fn();
    useChatStore.setState({
      blocks: [{ type: "elicitation", elicitationId: "elic_1", status: "pending" }] as AnyBlock[],
      submitApproval: submit,
    });
    try {
      // The approval hotkey binds first, as the app shell does.
      renderHook(() => useApproveHotkey());
      const onVoiceDiscard = vi.fn();
      render(<ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={onVoiceDiscard} />);
      const mic = screen.getByRole("button", { name: "Voice dictation" });
      fireEvent.click(mic);
      act(() => handlers.start?.({}));
      mic.focus();
      act(() => {
        mic.dispatchEvent(
          new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }),
        );
      });
      expect(onVoiceDiscard).toHaveBeenCalledTimes(1);
      expect(submit).not.toHaveBeenCalled();
    } finally {
      useChatStore.setState({ blocks: [], submitApproval });
    }
  });

  it("drops a late transcript that arrives after an Esc discard", () => {
    const onTranscript = vi.fn();
    render(<ComposerMicButton onTranscript={onTranscript} onVoiceDiscard={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => handlers.start?.({}));

    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    // A trailing final result races in before the recognizer's end event.
    act(() => handlers.result?.(resultEvent("trailing words")));

    expect(onTranscript).not.toHaveBeenCalled();
  });

  it.each(["Enter", "Escape"])(
    "keeps %s for dictation over a question that mounted first",
    (keyName) => {
      const onSubmit = vi.fn();
      const onReject = vi.fn();
      render(
        <AskUserQuestionForm
          elicitationId="elic_mic"
          questions={[
            { id: "pick", question: "Pick one", multiSelect: false, options: [{ label: "A" }] },
          ]}
          onSubmit={onSubmit}
          onReject={onReject}
        />,
      );
      // The viewer chose the answer, so Enter would submit it without dictation.
      fireEvent.click(screen.getByLabelText("A"));
      render(<ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={vi.fn()} />);
      fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
      act(() => handlers.start?.({}));

      fireEvent.keyDown(document.body, { key: keyName });

      expect(stopSpy).toHaveBeenCalledTimes(1);
      expect(onSubmit).not.toHaveBeenCalled();
      expect(onReject).not.toHaveBeenCalled();
    },
  );

  describe("restarts a take the browser ends on its own", () => {
    let now: number;
    beforeEach(() => {
      now = 1_000_000;
      vi.spyOn(Date, "now").mockImplementation(() => now);
    });
    afterEach(() => {
      vi.restoreAllMocks();
    });

    /** Click the mic and let the recognizer report it started. */
    function startTake(props: Partial<Parameters<typeof ComposerMicButton>[0]> = {}) {
      const view = render(<ComposerMicButton onTranscript={vi.fn()} {...props} />);
      const button = screen.getByRole("button", { name: "Voice dictation" });
      fireEvent.click(button);
      act(() => handlers.start?.({}));
      return { ...view, button };
    }

    it("restarts after a pause and keeps listening as one take", () => {
      const onTranscript = vi.fn();
      const onVoiceStart = vi.fn();
      const { button } = startTake({ onTranscript, onVoiceStart });

      now += 2_000;
      act(() => handlers.result?.(resultEvent("first phrase")));
      now += 1_500;
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "true");

      now += 100;
      act(() => handlers.start?.({}));
      now += 2_000;
      act(() => handlers.result?.(resultEvent("second phrase")));

      expect(onTranscript.mock.calls).toEqual([["first phrase"], ["second phrase"]]);
      // A restart continues the take, so the Esc snapshot is taken only once.
      expect(onVoiceStart).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "true");
    });

    it("restarts through a no-speech timeout without surfacing an error", async () => {
      const { button } = startTake();

      now += 8_000;
      act(() => handlers.error?.({ error: "no-speech" }));
      expect(button).toHaveAttribute("aria-pressed", "true");
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "true");
      expect(await hoverMicTooltip(button)).toHaveTextContent("Send dictation");
      expect(showToastMock).not.toHaveBeenCalled();
    });

    it("does not restart after the user stops", () => {
      const { button } = startTake();

      fireEvent.click(button);
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("does not restart after an Esc discard", () => {
      const onVoiceDiscard = vi.fn();
      const { button } = startTake({ onVoiceDiscard });

      act(() => {
        window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      });
      act(() => handlers.end?.({}));

      expect(onVoiceDiscard).toHaveBeenCalledTimes(1);
      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("ends the take when the user stops while a restart is starting", () => {
      const onVoiceStart = vi.fn();
      const { button } = startTake({ onVoiceStart });
      now += 3_000;
      act(() => handlers.end?.({}));
      expect(startSpy).toHaveBeenCalledTimes(2);

      fireEvent.click(button);
      // The restarted recognizer reports start after the stop, then ends.
      act(() => handlers.start?.({}));
      act(() => handlers.end?.({}));

      expect(onVoiceStart).toHaveBeenCalledTimes(1);
      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("does not restart once the composer is disabled", () => {
      const { button, rerender } = startTake();

      rerender(<ComposerMicButton onTranscript={vi.fn()} disabled />);
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("stops after a minute without recognized speech", () => {
      const { button } = startTake();
      now += 5_000;
      act(() => handlers.result?.(resultEvent("hello")));

      now += 59_000;
      act(() => handlers.end?.({}));
      expect(startSpy).toHaveBeenCalledTimes(2);
      act(() => handlers.start?.({}));

      now += 1_000;
      act(() => handlers.end?.({}));
      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "false");
      expect(showToastMock).not.toHaveBeenCalled();
    });

    it("gives up with an error when the recognizer keeps ending immediately", () => {
      const { button } = startTake();

      for (let restart = 0; restart < 3; restart += 1) {
        now += 200;
        act(() => handlers.end?.({}));
        act(() => handlers.start?.({}));
      }

      // Two quick restarts are tolerated; the third quick end ends the take.
      expect(startSpy).toHaveBeenCalledTimes(3);
      expect(button).toHaveAttribute("aria-pressed", "false");
      expect(showToastMock).toHaveBeenCalledWith(
        "Voice input stopped unexpectedly. Please try again.",
      );
    });

    it("does not restart a take that never reported start", () => {
      render(<ComposerMicButton onTranscript={vi.fn()} />);
      const button = screen.getByRole("button", { name: "Voice dictation" });
      fireEvent.click(button);

      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("ends the take when the stop lands before the restart reports start", () => {
      const { button } = startTake();
      now += 3_000;
      act(() => handlers.end?.({}));
      expect(startSpy).toHaveBeenCalledTimes(2);

      fireEvent.click(button);
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(2);
      expect(button).toHaveAttribute("aria-pressed", "false");
    });

    it("does not restart while the page is hidden", () => {
      const { button } = startTake();
      const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);

      now += 3_000;
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
      expect(showToastMock).not.toHaveBeenCalled();
      hidden.mockRestore();
    });

    it("ends the take on a fatal error instead of restarting", () => {
      const { button } = startTake();

      now += 3_000;
      act(() => handlers.error?.({ error: "audio-capture" }));
      act(() => handlers.end?.({}));

      expect(startSpy).toHaveBeenCalledTimes(1);
      expect(button).toHaveAttribute("aria-pressed", "false");
      expect(showToastMock).toHaveBeenCalledWith("Voice input isn't available on this device.");
    });
  });

  it("does not intercept Enter/Esc when not listening", () => {
    const onVoiceDiscard = vi.fn();
    render(<ComposerMicButton onTranscript={vi.fn()} onVoiceDiscard={onVoiceDiscard} />);
    // Never started listening.
    const enter = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    const esc = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    act(() => {
      window.dispatchEvent(enter);
      window.dispatchEvent(esc);
    });

    expect(stopSpy).not.toHaveBeenCalled();
    expect(onVoiceDiscard).not.toHaveBeenCalled();
    expect(enter.defaultPrevented).toBe(false);
    expect(esc.defaultPrevented).toBe(false);
  });
});

/** ServerInfo with dictation on; the other capabilities are irrelevant here. */
const DICTATION_INFO: ServerInfo = {
  accounts_enabled: false,
  single_user: false,
  login_url: null,
  needs_setup: false,
  databricks_features: false,
  managed_sandboxes_enabled: false,
  sandbox_provider: null,
  enabled_connections: [],
  sharing_mode: "on",
  public_sharing_enabled: true,
  comment_sharing_enabled: false,
  server_version: "test",
  smart_routing_enabled: false,
  smart_routing_sources: { external: false, oss: false },
  features: {},
  harness_install_enabled: false,
  installable_harnesses: [],
  dictation_available: true,
};

const NO_DICTATION_INFO: ServerInfo = {
  ...DICTATION_INFO,
  dictation_available: false,
};

function renderServerMode(
  props: Partial<React.ComponentProps<typeof ComposerMicButton>> = {},
  info: ServerInfo = DICTATION_INFO,
) {
  // No SpeechRecognition constructor → the component must pick server mode.
  vi.stubGlobal("SpeechRecognition", undefined);
  vi.stubGlobal("webkitSpeechRecognition", undefined);
  return render(
    <CapabilitiesContext.Provider value={info}>
      <ComposerMicButton onTranscript={vi.fn()} {...props} />
    </CapabilitiesContext.Provider>,
  );
}

async function clickMic(button = screen.getByRole("button", { name: "Voice dictation" })) {
  await act(async () => {
    fireEvent.click(button);
  });
}

/**
 * Run `body` with the Electron preload bridge present, as the desktop shell
 * exposes it; `bridge` adds shell methods (the macOS shell's startSystemDictation).
 */
async function inElectronShell(
  body: () => Promise<void> | void,
  bridge: Record<string, unknown> = {},
) {
  const w = window as unknown as Record<string, unknown>;
  const previous = w.omnigentDesktop;
  w.omnigentDesktop = { kind: "electron", ...bridge };
  try {
    await body();
  } finally {
    if (previous === undefined) delete w.omnigentDesktop;
    else w.omnigentDesktop = previous;
  }
}

/** A message box plus its mic, wired the way the desktop composers wire them. */
function MacDesktopComposer({
  info,
  enableHotkey = false,
  withInput = true,
}: {
  info: ServerInfo | "loading";
  enableHotkey?: boolean;
  withInput?: boolean;
}) {
  const inputRef = useRef<HTMLTextAreaElement>(null);
  return (
    <CapabilitiesContext.Provider value={info}>
      <textarea aria-label="Message" ref={inputRef} />
      <ComposerMicButton
        onTranscript={vi.fn()}
        enableHotkey={enableHotkey}
        inputRef={withInput ? inputRef : undefined}
      />
    </CapabilitiesContext.Provider>
  );
}

/** The platform's dictation chord: ⌘⌥V on macOS, Ctrl+Alt+V elsewhere. */
function dictationChord() {
  const mac = isMacPlatform();
  return new KeyboardEvent("keydown", {
    code: "KeyV",
    altKey: true,
    metaKey: mac,
    ctrlKey: !mac,
    bubbles: true,
    cancelable: true,
  });
}

describe("ComposerMicButton (server dictation)", () => {
  it("renders the button when the server advertises dictation", () => {
    renderServerMode();
    expect(screen.getByRole("button", { name: "Voice dictation" })).toBeInTheDocument();
  });

  it("renders nothing when neither Web Speech nor the server can help", () => {
    const { container } = renderServerMode({}, NO_DICTATION_INFO);
    expect(container).toBeEmptyDOMElement();
  });

  it("starts a session on click and reflects the recording state", async () => {
    renderServerMode();
    await clickMic();
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("shows a connecting state during the handshake, then flips to listening", async () => {
    // Hold the handshake open so the connecting window is observable (the real
    // first take cold-loads the model for up to ~40s).
    let resolveStart!: (s: SessionStub) => void;
    sessionStartMock = vi.fn((events: DictationSessionEvents) => {
      sessionEvents = events;
      return new Promise<SessionStub>((resolve) => {
        resolveStart = resolve;
      });
    });
    renderServerMode();
    const button = screen.getByRole("button", { name: "Voice dictation" });

    await act(async () => {
      fireEvent.click(button);
    });
    // Handshake in flight: busy, not yet pressed (no audio is flowing).
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(await hoverMicTooltip(button)).toHaveTextContent("Starting voice input…");

    await act(async () => {
      resolveStart({ stop: sessionStopMock, cancel: sessionCancelMock });
    });
    // Ready: the take is live and the spinner is gone.
    expect(button).toHaveAttribute("aria-busy", "false");
    expect(button).toHaveAttribute("aria-pressed", "true");
  });

  it("routes partials to onInterim and finals to onTranscript", async () => {
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    renderServerMode({ onTranscript, onInterim });
    await clickMic();

    act(() => sessionEvents?.onPartial("hello wor"));
    expect(onInterim).toHaveBeenCalledWith("hello wor");
    expect(onTranscript).not.toHaveBeenCalled();

    act(() => sessionEvents?.onFinal("Hello, world."));
    expect(onTranscript).toHaveBeenCalledWith("Hello, world.");
  });

  it.each([true, false])(
    "only the focused mic sends and no approval fires (Mac %s)",
    async (mac) => {
      const { blocks, submitApproval } = useChatStore.getState();
      const approve = vi.fn();
      useChatStore.setState({
        blocks: [
          { type: "elicitation", elicitationId: "pending", status: "pending" },
        ] as AnyBlock[],
        submitApproval: approve,
      });
      try {
        renderHook(() => useApproveHotkey(mac));
        const sendMain = vi.fn();
        const sendSide = vi.fn();
        renderServerMode({ onVoiceSend: sendMain });
        renderServerMode({ onVoiceSend: sendSide });
        const [main, side] = screen.getAllByRole("button");
        await clickMic(side);
        await clickMic(main);
        side.focus();
        await act(async () => {
          fireEvent.keyDown(side, { key: "Enter", metaKey: mac, ctrlKey: !mac });
        });
        expect(sendSide).toHaveBeenCalledTimes(1);
        expect(sendMain).not.toHaveBeenCalled();
        expect(main).toHaveAttribute("aria-pressed", "true");
        expect(approve).not.toHaveBeenCalled();
      } finally {
        useChatStore.setState({ blocks, submitApproval });
      }
    },
  );

  it("keeps host keys outside an embedded mic and reserves the embedded chord for dictation", async () => {
    const host = document.createElement("div");
    document.body.append(host);
    const root = document.createElement("div");
    host.attachShadow({ mode: "open" }).append(root);
    setEmbedRoot(root);
    const { blocks, submitApproval } = useChatStore.getState();
    const approve = vi.fn();
    const send = vi.fn();
    useChatStore.setState({
      blocks: [{ type: "elicitation", elicitationId: "pending", status: "pending" }] as AnyBlock[],
      submitApproval: approve,
    });
    try {
      renderHook(() => useApproveHotkey(false), { wrapper: EmbeddedProvider });
      render(
        <EmbeddedProvider>
          <ComposerMicButton onTranscript={vi.fn()} onVoiceSend={send} />
        </EmbeddedProvider>,
        { container: root },
      );
      const mic = root.querySelector("button")!;
      fireEvent.click(mic);
      act(() => handlers.start?.({}));
      expect(fireEvent.keyDown(host, { key: "Enter" })).toBe(true);
      expect(stopSpy).not.toHaveBeenCalled();
      fireEvent.keyDown(mic, { key: "Enter", ctrlKey: true, composed: true });
      act(() => handlers.end?.({}));
      expect(send).toHaveBeenCalledOnce();
      fireEvent.keyDown(mic, { key: "Enter", ctrlKey: true, composed: true, repeat: true });
      expect(approve).not.toHaveBeenCalled();
      fireEvent.keyUp(mic, { key: "Enter", composed: true });
      fireEvent.keyDown(mic, { key: "Enter", ctrlKey: true, composed: true });
      expect(approve).toHaveBeenCalledOnce();
    } finally {
      setEmbedRoot(null);
      host.remove();
      useChatStore.setState({ blocks, submitApproval });
    }
  });

  it("leaves neutral Enter and Escape alone when another split pane is zoomed", async () => {
    const onVoiceSend = vi.fn();
    const { container } = renderServerMode({ onVoiceSend });
    await clickMic();
    container.setAttribute("aria-hidden", "true");
    container.style.visibility = "hidden";
    expect(fireEvent.keyDown(document.body, { key: "Enter" })).toBe(true);
    expect(fireEvent.keyDown(document.body, { key: "Escape" })).toBe(true);
    expect(sessionStopMock).not.toHaveBeenCalled();
    expect(sessionCancelMock).not.toHaveBeenCalled();
    expect(onVoiceSend).not.toHaveBeenCalled();
  });

  it("leaves terminal and page keys alone when a grid chat is inert", async () => {
    const onVoiceSend = vi.fn();
    const { container } = renderServerMode({ onVoiceSend });
    await clickMic();
    container.setAttribute("inert", "");
    const terminal = render(<div className="xterm" />).container.firstElementChild!;
    expect(fireEvent.keyDown(terminal, { key: "Enter" })).toBe(true);
    expect(fireEvent.keyDown(document.body, { key: "Enter" })).toBe(true);
    expect(sessionStopMock).not.toHaveBeenCalled();
    expect(onVoiceSend).not.toHaveBeenCalled();
  });

  it.each([true, false])(
    "does not send to a listening mic when another editor owns Enter (primary %s)",
    async (primary) => {
      const onVoiceSend = vi.fn();
      render(
        <>
          <textarea data-composer-input="" />
          <textarea data-composer-input="" />
          <input />
        </>,
      );
      const [main, side, search] = screen.getAllByRole("textbox");
      renderServerMode({
        enableHotkey: primary,
        inputRef: { current: (primary ? main : side) as HTMLTextAreaElement },
        onVoiceSend,
      });
      await clickMic();
      expect(fireEvent.keyDown(primary ? side : main, { key: "Enter" })).toBe(true);
      expect(fireEvent.keyDown(search, { key: "Enter" })).toBe(true);
      expect(sessionStopMock).not.toHaveBeenCalled();
      expect(onVoiceSend).not.toHaveBeenCalled();
    },
  );

  it.each(["failed", "retained"])(
    "holds Enter repeats through a %s finish until release",
    async (outcome) => {
      const send = vi.fn();
      render(<textarea onKeyDown={send} />);
      const editor = screen.getByRole("textbox") as HTMLTextAreaElement;
      sessionStopMock.mockResolvedValue(outcome === "failed" ? null : "tail");
      renderServerMode({ inputRef: { current: editor } });
      await clickMic();
      await act(async () => {
        fireEvent.keyDown(editor, { key: "Enter" });
      });
      expect(screen.getByRole("button")).toHaveAttribute("aria-pressed", "false");
      fireEvent.keyDown(editor, { key: "Enter", repeat: true });
      expect(send).not.toHaveBeenCalled();
      fireEvent.keyUp(editor, { key: "Enter" });
      fireEvent.keyDown(editor, { key: "Enter" });
      expect(send).toHaveBeenCalledOnce();
    },
  );

  it("leaves Enter on workspace controls and menu items to their owners", async () => {
    const activate = vi.fn();
    const controls = render(
      <>
        <code role="button" tabIndex={0} onKeyDown={activate} />
        <a role="button" tabIndex={0} onKeyDown={activate} />
        <div role="menuitem" tabIndex={0} onKeyDown={activate} />
      </>,
    );
    renderServerMode();
    await clickMic();
    for (const control of controls.container.querySelectorAll<HTMLElement>("[role]")) {
      control.focus();
      expect(fireEvent.keyDown(control, { key: "Enter" })).toBe(true);
    }
    expect(activate).toHaveBeenCalledTimes(3);
    expect(sessionStopMock).not.toHaveBeenCalled();
  });

  async function delayedFinish(shortcut = false) {
    vi.stubGlobal("SpeechRecognition", undefined);
    vi.stubGlobal("webkitSpeechRecognition", undefined);
    let acknowledge!: (tail: string | null) => void;
    sessionStopMock.mockReturnValue(
      new Promise<string | null>((resolve) => {
        acknowledge = resolve;
      }),
    );
    const send = vi.fn();
    function Composer() {
      const [draft, setDraft] = useState("draft");
      const inputRef = useRef<HTMLTextAreaElement>(null);
      const dictation = useDictationInsert(draft, setDraft, inputRef);
      const submit = () => {
        if (!dictation.deferSend()) send(draft);
      };
      return (
        <CapabilitiesContext.Provider value={DICTATION_INFO}>
          <textarea
            ref={inputRef}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
          />
          <ComposerMicButton
            enableHotkey
            inputRef={inputRef}
            onTranscript={dictation.appendFinal}
            onInterim={dictation.replaceInterim}
            onFinishStart={dictation.beginFinish}
            onListeningChange={(listening) => {
              if (!listening) dictation.release();
            }}
            onVoiceDiscard={() => setDraft("draft")}
            onVoiceSend={submit}
          />
          <button type="button" onClick={submit}>
            Send
          </button>
        </CapabilitiesContext.Provider>
      );
    }
    render(<Composer />);
    await clickMic();
    const editor = screen.getByRole("textbox");
    if (shortcut) fireEvent(window, dictationChord());
    else fireEvent.keyDown(editor, { key: "Enter" });
    expect(sessionStopMock).toHaveBeenCalledOnce();
    return { editor, send, acknowledge, submit: () => fireEvent.click(screen.getByText("Send")) };
  }

  it.each(["", "last words"])(
    "keeps edits after Enter unsent when the tail is %s",
    async (tail) => {
      const { editor, send, acknowledge } = await delayedFinish();
      fireEvent.change(editor, { target: { value: "replacement" } });
      await act(async () => acknowledge(tail));
      expect(editor).toHaveValue("replacement");
      expect(send).not.toHaveBeenCalled();
    },
  );

  it("releases Send immediately on Escape during a flush", async () => {
    const { editor, send, acknowledge, submit } = await delayedFinish();
    fireEvent.keyDown(editor, { key: "Escape" });
    submit();
    expect(send).toHaveBeenCalledWith("draft");
    await act(async () => acknowledge("late"));
    expect(send).toHaveBeenCalledOnce();
    expect(editor).toHaveValue("draft");
  });

  it("upgrades a shortcut stop on Enter without starting a second flush", async () => {
    const { editor, send, acknowledge } = await delayedFinish(true);
    fireEvent.keyDown(editor, { key: "Enter" });
    expect(sessionStopMock).toHaveBeenCalledOnce();
    await act(async () => acknowledge("tail"));
    expect(send).toHaveBeenCalledExactlyOnceWith("draft tail");
  });

  it.each(["tail", null])(
    "defers explicit Send during shortcut stop until acknowledgment %s",
    async (tail) => {
      const { send, acknowledge, submit } = await delayedFinish(true);
      submit();
      expect(send).not.toHaveBeenCalled();
      await act(async () => acknowledge(tail));
      expect(send).toHaveBeenCalledTimes(tail ? 1 : 0);
      if (tail) expect(send).toHaveBeenCalledWith("draft tail");
    },
  );

  it("ignores a delayed server tail after disable and re-enable", async () => {
    const onVoiceSend = vi.fn();
    const onTranscript = vi.fn();
    let resolveStop!: (text: string) => void;
    sessionStopMock.mockReturnValue(
      new Promise<string>((resolve) => {
        resolveStop = resolve;
      }),
    );
    const view = renderServerMode({ onVoiceSend, onTranscript });
    await clickMic();
    await clickMic();
    const mic = (disabled: boolean) => (
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton
          disabled={disabled}
          onVoiceSend={onVoiceSend}
          onTranscript={onTranscript}
        />
      </CapabilitiesContext.Provider>
    );
    view.rerender(mic(true));
    view.rerender(mic(false));
    await act(async () => {
      resolveStop("late correction");
    });
    expect(onVoiceSend).not.toHaveBeenCalled();
    expect(onTranscript).not.toHaveBeenCalled();
  });

  it.each(["editor", "outside"])("routes plain Enter to one take with focus %s", async (focus) => {
    const sendMain = vi.fn();
    const sendSide = vi.fn();
    render(<textarea />);
    const editor = screen.getByRole("textbox") as HTMLTextAreaElement;
    renderServerMode({ inputRef: { current: editor }, onVoiceSend: sendMain });
    renderServerMode({ onVoiceSend: sendSide });
    const [main, side] = screen.getAllByRole("button");
    await clickMic(main);
    await clickMic(side);
    const target = focus === "editor" ? editor : document.body;
    target.focus();
    await act(async () => {
      fireEvent.keyDown(target, { key: "Enter" });
    });
    expect(sendMain).toHaveBeenCalledTimes(focus === "editor" ? 1 : 0);
    expect(sendSide).toHaveBeenCalledTimes(focus === "editor" ? 0 : 1);
  });

  it("keeps the visible partial for review on a failed stop", async () => {
    const onVoiceSend = vi.fn();
    const onInterim = vi.fn();
    sessionStopMock.mockResolvedValue(null);
    renderServerMode({ onVoiceSend, onInterim });
    await clickMic();
    act(() => sessionEvents?.onPartial("except the last one"));
    await clickMic();
    expect(onInterim).toHaveBeenCalledExactlyOnceWith("except the last one");
    expect(onVoiceSend).not.toHaveBeenCalled();
    expect(showToastMock).toHaveBeenCalledWith(expect.stringContaining("Check the draft"));
  });

  it("stop click flushes the tail into onTranscript and sends once", async () => {
    const onTranscript = vi.fn();
    const onVoiceSend = vi.fn();
    const onVoiceDiscard = vi.fn();
    sessionStopMock = vi.fn(async () => "tail words");
    renderServerMode({ onTranscript, onVoiceSend, onVoiceDiscard });
    await clickMic();
    await clickMic();

    expect(sessionStopMock).toHaveBeenCalledTimes(1);
    expect(onTranscript).toHaveBeenCalledWith("tail words");
    expect(onVoiceSend).toHaveBeenCalledTimes(1);
    expect(onVoiceDiscard).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );

    onTranscript.mockClear();
    act(() => {
      sessionEvents?.onPartial("late partial");
      sessionEvents?.onFinal("late final");
    });
    expect(onTranscript).not.toHaveBeenCalled();
    expect(onVoiceSend).toHaveBeenCalledTimes(1);
  });

  it("stop with an empty tail clears the interim region and still sends", async () => {
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    const onVoiceSend = vi.fn();
    renderServerMode({ onTranscript, onInterim, onVoiceSend });
    await clickMic();
    await clickMic();

    expect(onTranscript).not.toHaveBeenCalled();
    expect(onInterim).toHaveBeenCalledWith("");
    expect(onVoiceSend).toHaveBeenCalledTimes(1);
  });

  it("surfaces mic permission denial in the tooltip and a toast", async () => {
    sessionStartMock = vi.fn(async () => {
      throw new DOMException("denied", "NotAllowedError");
    });
    renderServerMode();
    await clickMic();
    const message = "Microphone access denied. Allow access and try again.";
    const button = screen.getByRole("button", { name: "Voice dictation" });
    expect(await hoverMicTooltip(button)).toHaveTextContent(message);
    expect(showToastMock).toHaveBeenCalledWith(message);
  });

  it("a mid-take transport error resets state and surfaces the failure", async () => {
    const onInterim = vi.fn();
    renderServerMode({ onInterim });
    await clickMic();

    act(() => sessionEvents?.onError("dictation failed"));
    const button = screen.getByRole("button", { name: "Voice dictation" });
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(await hoverMicTooltip(button)).toHaveTextContent(
      "Voice input failed. Please try again.",
    );
    expect(showToastMock).toHaveBeenCalledWith("Voice input failed. Please try again.");
    // No partial was in flight, so the interim region is just cleared.
    expect(onInterim).toHaveBeenCalledWith("");
  });

  it("preserves an in-flight partial when a take crashes", async () => {
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    renderServerMode({ onTranscript, onInterim });
    await clickMic();

    // The user has spoken; a partial is showing but hasn't finalized.
    act(() => sessionEvents?.onPartial("half a sentence"));
    onInterim.mockClear();

    act(() => sessionEvents?.onError("dictation failed"));
    // The partial is pinned as a final rather than blanked, so the words survive.
    expect(onTranscript).toHaveBeenCalledWith("half a sentence");
    expect(onInterim).not.toHaveBeenCalledWith("");
  });

  it("allows server fallback before start on the take after Escape", async () => {
    render(
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} />
      </CapabilitiesContext.Provider>,
    );
    await clickMic();
    act(() => handlers.start?.({}));
    fireEvent.keyDown(window, { key: "Escape" });
    act(() => handlers.end?.({}));
    await clickMic();
    await act(async () => handlers.error?.({ error: "network" }));
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button")).toHaveAttribute("aria-pressed", "true");
  });

  it.each(["network", "service-not-allowed"])("falls back on %s", async (error) => {
    // The browser exposes Web Speech but its service rejects the request.
    // Server transcription can still use the client's microphone.
    const onInterim = vi.fn();
    render(
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} onInterim={onInterim} />
      </CapabilitiesContext.Provider>,
    );
    const button = screen.getByRole("button", { name: "Voice dictation" });

    fireEvent.click(button);
    expect(startSpy).toHaveBeenCalledTimes(1);
    await act(async () => handlers.error?.({ error }));

    // The take restarted on the server path, with no error tooltip for
    // the silent switch, and partials flow.
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
    expect(button).toHaveAttribute("aria-pressed", "true");
    expect(await hoverMicTooltip(button)).toHaveTextContent("Send dictation");
    act(() => sessionEvents?.onPartial("via server"));
    expect(onInterim).toHaveBeenCalledWith("via server");

    // Stale events from the dead recognizer must not clobber the live
    // server take's state (Chrome fires "end" after a failed start).
    act(() => handlers.end?.({}));
    expect(button).toHaveAttribute("aria-pressed", "true");

    // The fallback is per take, not sticky: after stopping, the next
    // take tries Web Speech again (a transient Chrome blip must not
    // permanently downgrade the page to the server model).
    await clickMic(); // stop the server take
    await clickMic(); // next take
    expect(startSpy).toHaveBeenCalledTimes(2);
    expect(sessionStartMock).toHaveBeenCalledTimes(1);
  });

  it("reports a busy server distinctly from a broken one", async () => {
    const { DictationBusyError } = await import("@/lib/dictation");
    sessionStartMock = vi.fn(async () => {
      throw new DictationBusyError("at capacity");
    });
    renderServerMode();
    await clickMic();
    const button = screen.getByRole("button", { name: "Voice dictation" });
    expect(await hoverMicTooltip(button)).toHaveTextContent(
      "Voice input is busy. Please try again shortly.",
    );
  });

  it.each(["network", "service-not-allowed"])("reports %s without a server", async (error) => {
    render(
      <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} />
      </CapabilitiesContext.Provider>,
    );
    const button = screen.getByRole("button", { name: "Voice dictation" });
    fireEvent.click(button);
    await act(async () => handlers.error?.({ error }));
    expect(sessionStartMock).not.toHaveBeenCalled();
    expect(await hoverMicTooltip(button)).toHaveTextContent(
      "Voice input isn't available on this device.",
    );
    expect(showToastMock).toHaveBeenCalledWith("Voice input isn't available on this device.");
  });

  it("cancels the session when the composer goes disabled mid-take", async () => {
    const { rerender } = renderServerMode();
    await clickMic();

    rerender(
      <CapabilitiesContext.Provider value={DICTATION_INFO}>
        <ComposerMicButton onTranscript={vi.fn()} disabled />
      </CapabilitiesContext.Provider>,
    );
    expect(sessionCancelMock).toHaveBeenCalledTimes(1);
  });

  it("fires onVoiceStart when a server take begins", async () => {
    const onVoiceStart = vi.fn();
    renderServerMode({ onVoiceStart });
    await clickMic();
    expect(onVoiceStart).toHaveBeenCalledTimes(1);
  });

  it("in Electron goes straight to the server, skipping the doomed Web Speech take", async () => {
    // Electron HAS a SpeechRecognition constructor but no backend: a Web Speech
    // take always fails with "network" and only then falls back, a visible ~1s
    // stall. With the server available the button must skip it entirely.
    await inElectronShell(async () => {
      render(
        <CapabilitiesContext.Provider value={DICTATION_INFO}>
          <ComposerMicButton onTranscript={vi.fn()} />
        </CapabilitiesContext.Provider>,
      );
      await clickMic();

      // Server path taken directly; the Web Speech recognizer never started.
      expect(sessionStartMock).toHaveBeenCalledTimes(1);
      expect(startSpy).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
        "aria-pressed",
        "true",
      );
    });
  });

  it("in Electron without server dictation or macOS Dictation, offers no mic and an inert hotkey", async () => {
    // Electron's Web Speech has no backend, so without the server (or the macOS
    // shell's Dictation) no path can work — a mic there could only fail.
    await inElectronShell(async () => {
      render(
        <CapabilitiesContext.Provider value={NO_DICTATION_INFO}>
          <ComposerMicButton onTranscript={vi.fn()} enableHotkey />
        </CapabilitiesContext.Provider>,
      );
      expect(screen.queryByRole("button", { name: "Voice dictation" })).toBeNull();
      const chord = dictationChord();
      await act(async () => {
        window.dispatchEvent(chord);
      });
      // The hook preventDefaults a chord it handles, so an unbound hotkey
      // leaves the event untouched.
      expect(chord.defaultPrevented).toBe(false);
      expect(startSpy).not.toHaveBeenCalled();
      expect(sessionStartMock).not.toHaveBeenCalled();
      expect(showToastMock).not.toHaveBeenCalled();
    });
  });

  it("in Electron, offers the mic and hotkey only once the server advertises dictation", async () => {
    await inElectronShell(async () => {
      const { rerender } = render(
        <CapabilitiesContext.Provider value="loading">
          <ComposerMicButton onTranscript={vi.fn()} enableHotkey />
        </CapabilitiesContext.Provider>,
      );
      // Nothing can be offered while the capability probe is in flight.
      expect(screen.queryByRole("button", { name: "Voice dictation" })).toBeNull();
      const loadingChord = dictationChord();
      await act(async () => {
        window.dispatchEvent(loadingChord);
      });
      expect(loadingChord.defaultPrevented).toBe(false);
      expect(sessionStartMock).not.toHaveBeenCalled();

      rerender(
        <CapabilitiesContext.Provider value={DICTATION_INFO}>
          <ComposerMicButton onTranscript={vi.fn()} enableHotkey />
        </CapabilitiesContext.Provider>,
      );
      expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
        "aria-pressed",
        "false",
      );
      const chord = dictationChord();
      await act(async () => {
        window.dispatchEvent(chord);
      });
      expect(chord.defaultPrevented).toBe(true);
      expect(sessionStartMock).toHaveBeenCalledTimes(1);
      expect(constructSpy).not.toHaveBeenCalled();
      expect(startSpy).not.toHaveBeenCalled();
    });
  });

  it("on macOS without server dictation, hands the take to macOS Dictation in the message box", async () => {
    // macOS Dictation types into the field focused when it starts, so record
    // the focus at the moment the shell is asked.
    const focusedAtStart: (Element | null)[] = [];
    const startSystemDictation = vi.fn(async () => {
      focusedAtStart.push(document.activeElement);
      return true;
    });
    await inElectronShell(
      async () => {
        render(<MacDesktopComposer info={NO_DICTATION_INFO} enableHotkey />);
        const message = screen.getByRole("textbox", { name: "Message" });
        const mic = screen.getByRole("button", { name: "Voice dictation" });
        expect(message).not.toHaveFocus();

        await clickMic();
        expect(focusedAtStart).toEqual([message]);

        // The hotkey works from anywhere, so focus starts elsewhere this time.
        mic.focus();
        const chord = dictationChord();
        await act(async () => {
          window.dispatchEvent(chord);
        });
        expect(chord.defaultPrevented).toBe(true);
        expect(focusedAtStart).toEqual([message, message]);

        // macOS owns the take: no in-app take, listening state, or error.
        expect(sessionStartMock).not.toHaveBeenCalled();
        expect(startSpy).not.toHaveBeenCalled();
        expect(screen.getByRole("button", { name: "Voice dictation" })).toHaveAttribute(
          "aria-pressed",
          "false",
        );
        expect(showToastMock).not.toHaveBeenCalled();
      },
      { startSystemDictation },
    );
  });

  it("on macOS, prefers server dictation over macOS Dictation", async () => {
    const startSystemDictation = vi.fn(async () => true);
    await inElectronShell(
      async () => {
        render(<MacDesktopComposer info={DICTATION_INFO} />);
        await clickMic();
        expect(sessionStartMock).toHaveBeenCalledTimes(1);
        expect(startSystemDictation).not.toHaveBeenCalled();
      },
      { startSystemDictation },
    );
  });

  it("on macOS, offers the fallback only once the server reports no dictation", async () => {
    const startSystemDictation = vi.fn(async () => true);
    await inElectronShell(
      () => {
        const { rerender } = render(<MacDesktopComposer info="loading" />);
        // The server may still turn out to dictate; offer nothing until it answers.
        expect(screen.queryByRole("button", { name: "Voice dictation" })).toBeNull();
        rerender(<MacDesktopComposer info={NO_DICTATION_INFO} />);
        expect(screen.getByRole("button", { name: "Voice dictation" })).toBeInTheDocument();
      },
      { startSystemDictation },
    );
  });

  it("on macOS, reports when the shell can't start macOS Dictation", async () => {
    const startSystemDictation = vi.fn(async () => false);
    await inElectronShell(
      async () => {
        render(<MacDesktopComposer info={NO_DICTATION_INFO} />);
        await clickMic();
        expect(showToastMock).toHaveBeenCalledWith("Voice input isn't available on this device.");
      },
      { startSystemDictation },
    );
  });

  it("on macOS, offers no fallback without a message box to type into", async () => {
    await inElectronShell(
      () => {
        render(<MacDesktopComposer info={NO_DICTATION_INFO} withInput={false} />);
        expect(screen.queryByRole("button", { name: "Voice dictation" })).toBeNull();
      },
      { startSystemDictation: vi.fn(async () => true) },
    );
  });

  it("Enter while listening ends the server take via stop and sends the tail", async () => {
    const onTranscript = vi.fn();
    const onVoiceDiscard = vi.fn();
    const onVoiceSend = vi.fn();
    sessionStopMock = vi.fn(async () => "tail words");
    renderServerMode({ onTranscript, onVoiceDiscard, onVoiceSend });
    await clickMic();

    const e = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    await act(async () => {
      window.dispatchEvent(e);
    });

    expect(sessionStopMock).toHaveBeenCalledTimes(1);
    expect(sessionCancelMock).not.toHaveBeenCalled();
    expect(onTranscript).toHaveBeenCalledWith("tail words");
    expect(onVoiceSend).toHaveBeenCalledTimes(1);
    expect(onVoiceDiscard).not.toHaveBeenCalled();
    expect(e.defaultPrevented).toBe(true);
  });

  it("Shift+Enter while a server take is live does not stop or send", async () => {
    const onVoiceSend = vi.fn();
    renderServerMode({ onVoiceSend });
    await clickMic();

    const e = new KeyboardEvent("keydown", {
      key: "Enter",
      shiftKey: true,
      bubbles: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(e);
    });
    expect(sessionStopMock).not.toHaveBeenCalled();
    expect(onVoiceSend).not.toHaveBeenCalled();
    expect(e.defaultPrevented).toBe(false);
  });

  it("Esc while listening cancels the server take and discards, dropping late results", async () => {
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    const onVoiceDiscard = vi.fn();
    const onVoiceSend = vi.fn();
    renderServerMode({ onTranscript, onInterim, onVoiceDiscard, onVoiceSend });
    await clickMic();

    const e = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    act(() => {
      window.dispatchEvent(e);
    });

    expect(sessionCancelMock).toHaveBeenCalledTimes(1);
    expect(sessionStopMock).not.toHaveBeenCalled();
    expect(onVoiceDiscard).toHaveBeenCalledTimes(1);
    expect(e.defaultPrevented).toBe(true);

    // A partial/final racing in after the cancel must not repopulate the
    // composer the parent just reverted.
    onInterim.mockClear();
    onTranscript.mockClear();
    act(() => {
      sessionEvents?.onPartial("late partial");
      sessionEvents?.onFinal("late final");
    });
    expect(onInterim).not.toHaveBeenCalled();
    expect(onTranscript).not.toHaveBeenCalled();
    expect(onVoiceSend).not.toHaveBeenCalled();
  });
});
