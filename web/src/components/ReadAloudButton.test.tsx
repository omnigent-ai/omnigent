import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Profiler } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type * as Identity from "@/lib/identity";
import type * as VoicePreferences from "@/lib/voicePreferences";
import { ReadAloudButton } from "./ReadAloudButton";
import { stopReadAloud } from "@/lib/readAloud";

const mocks = vi.hoisted(() => ({
  toast: vi.fn(),
  fetch: vi.fn(),
  cloud: false,
  ready: true,
  olderServer404: false,
  voiceEnabled: true,
  scope: "test",
  ttsProfile: "custom",
  serverInfo: {
    dictation_available: false,
    voice: {
      enabled: true,
      allow_cloud: true,
      custom_cloud_allowed: true,
      default_profile: "local",
      default_dictation_engine: "sherpa",
      profiles: [
        {
          id: "reader",
          label: "Reader",
          transcription: { provider: "auto" },
          synthesis: { provider: "openai" },
        },
        {
          id: "local",
          label: "Local",
          transcription: { provider: "auto" },
          synthesis: { provider: "browser" },
        },
      ],
      transcription_providers: [],
      synthesis_providers: [
        {
          id: "browser",
          label: "Browser Speech Synthesis",
          roles: ["synthesis"],
          available: true,
          unavailable_reason: null,
          external_data: false,
          data_destination: "Local browser",
          streaming: false,
          models: [],
          default_model: null,
          voices: [],
          default_voice: null,
          supports_language: true,
          supports_keyterms: false,
          supports_speed: true,
        },
        {
          id: "openai",
          label: "OpenAI Text-to-Speech",
          roles: ["synthesis"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI API",
          streaming: true,
          models: ["gpt-realtime-2.1-mini"],
          default_model: "gpt-realtime-2.1-mini",
          voices: [{ id: "coral", label: "Coral" }],
          default_voice: "coral",
          supports_language: false,
          supports_keyterms: false,
          supports_speed: true,
        },
      ],
    },
  },
}));

vi.mock("@/lib/voicePreferences", async (importOriginal) => {
  const original = await importOriginal<typeof VoicePreferences>();
  const preferences = () =>
    mocks.olderServer404
      ? original.DEFAULT_VOICE_PREFERENCES
      : {
          ...original.DEFAULT_VOICE_PREFERENCES,
          stt_language: "ja",
          tts_profile: mocks.cloud ? mocks.ttsProfile : "local",
          tts_provider: mocks.cloud ? "openai" : "browser",
          cloud_opt_in: mocks.cloud,
        };
  const capabilities = () =>
    mocks.olderServer404 ? null : { ...mocks.serverInfo.voice, enabled: mocks.voiceEnabled };
  return {
    ...original,
    useVoiceScope: () => mocks.scope,
    voiceScopeKey: () => mocks.scope,
    useLiveVoiceCapabilities: capabilities,
    useVoicePreferences: preferences,
    confirmedVoiceSettings: () =>
      mocks.olderServer404
        ? { preferences: original.DEFAULT_VOICE_PREFERENCES, capabilities: null }
        : mocks.ready
          ? { preferences: preferences(), capabilities: capabilities() }
          : null,
  };
});

vi.mock("@/components/ui/toast", () => ({
  showToast: mocks.toast,
}));

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof Identity>()),
  authenticatedFetch: mocks.fetch,
}));

describe("ReadAloudButton", () => {
  const speakSpy = vi.fn();
  const cancelSpy = vi.fn();
  const localVoice = { lang: navigator.language, localService: true };
  const remoteVoice = { lang: navigator.language, localService: false };
  const getVoices = vi.fn(() => [remoteVoice, localVoice]);

  beforeEach(() => {
    mocks.cloud = false;
    mocks.ready = true;
    mocks.olderServer404 = false;
    mocks.voiceEnabled = true;
    mocks.scope = "test";
    mocks.ttsProfile = "custom";
    getVoices.mockReturnValue([remoteVoice, localVoice]);
    stopReadAloud();
    mocks.toast.mockReset();
    mocks.fetch.mockReset();
    speakSpy.mockReset();
    cancelSpy.mockReset();

    Object.defineProperty(window, "speechSynthesis", {
      configurable: true,
      value: Object.assign(new EventTarget(), { speak: speakSpy, cancel: cancelSpy, getVoices }),
    });
    class MockUtterance {
      text: string;
      rate = 1;
      onend: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(text: string) {
        this.text = text;
      }
    }
    Object.defineProperty(window, "SpeechSynthesisUtterance", {
      configurable: true,
      value: MockUtterance,
    });
  });

  afterEach(() => {
    stopReadAloud();
    cleanup();
    vi.unstubAllGlobals();
  });

  it("plays and stops completed assistant replies via Browser Speech Synthesis by default", () => {
    render(
      <TooltipProvider>
        <ReadAloudButton messageId="msg-1" text={"All tests pass.\n```ts\nconst x = 1;\n```"} />
      </TooltipProvider>,
    );

    const btn = screen.getByTestId("read-aloud-message");
    expect(btn).toHaveAttribute("data-read-aloud-state", "idle");

    fireEvent.click(btn);
    expect(speakSpy).toHaveBeenCalledTimes(1);
    const utterance = speakSpy.mock.calls[0][0] as SpeechSynthesisUtterance;
    expect(utterance.voice).toBe(localVoice);
    expect(utterance.text).toContain("All tests pass.");
    expect(utterance.text).toContain("Code block omitted.");
    expect(utterance.text).not.toContain("const x = 1");
    expect(btn).toHaveAttribute("data-read-aloud-state", "playing");

    // Clicking again stops playback immediately.
    fireEvent.click(btn);
    expect(cancelSpy).toHaveBeenCalled();
    expect(btn).toHaveAttribute("data-read-aloud-state", "idle");
  });

  it("reports that local playback is unavailable when only remote voices match", async () => {
    getVoices.mockReturnValue([remoteVoice, { lang: "zxx", localService: true }]);
    render(
      <TooltipProvider>
        <ReadAloudButton messageId="msg-1" text="Keep this reply local." />
      </TooltipProvider>,
    );
    fireEvent.click(screen.getByTestId("read-aloud-message"));
    expect(speakSpy).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining("unavailable"));
    });
  });

  it("waits for local voices to load before speaking", async () => {
    getVoices.mockReturnValue([]);
    render(
      <TooltipProvider>
        <ReadAloudButton messageId="late" text="Hello." />
      </TooltipProvider>,
    );
    const button = screen.getByTestId("read-aloud-message");
    fireEvent.click(button);
    expect(button).toHaveAttribute("data-read-aloud-state", "loading");
    expect(speakSpy).not.toHaveBeenCalled();
    getVoices.mockReturnValue([remoteVoice, localVoice]);
    window.speechSynthesis.dispatchEvent(new Event("voiceschanged"));
    await waitFor(() => expect(speakSpy).toHaveBeenCalledOnce());
    expect(speakSpy.mock.calls[0][0].voice).toBe(localVoice);
  });

  it.each(["loading", "retired"])("blocks playback while the selection is %s", async (reason) => {
    mocks.ready = reason !== "loading";
    mocks.cloud = reason === "retired";
    mocks.ttsProfile = "retired";
    render(
      <TooltipProvider>
        <ReadAloudButton messageId="blocked" text="Private reply" />
      </TooltipProvider>,
    );
    fireEvent.click(screen.getByTestId("read-aloud-message"));
    await waitFor(() =>
      expect(mocks.toast).toHaveBeenCalledWith(
        expect.stringContaining(mocks.ready ? "Select a server-authorized" : "settings must load"),
      ),
    );
    expect(speakSpy).not.toHaveBeenCalled();
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it("reuses the paid clip after a gesture rejection and preserves the requested profile", async () => {
    mocks.cloud = true;
    mocks.ttsProfile = "reader";
    const play = vi
      .fn()
      .mockRejectedValueOnce(new DOMException("Tap required", "NotAllowedError"))
      .mockResolvedValueOnce(undefined);
    vi.stubGlobal(
      "Audio",
      class {
        play = play;
        pause = vi.fn();
      },
    );
    vi.stubGlobal("MediaSource", undefined);
    vi.stubGlobal("AudioContext", undefined);
    vi.stubGlobal(
      "URL",
      class extends URL {
        static override createObjectURL = () => "blob:voice-test";
        static override revokeObjectURL = vi.fn();
      },
    );
    mocks.fetch.mockResolvedValue(
      new Response("ID3", { headers: { "Content-Type": "audio/mpeg" } }),
    );
    render(
      <TooltipProvider>
        <ReadAloudButton messageId="gesture" text={"a".repeat(4200)} />
      </TooltipProvider>,
    );
    const button = screen.getByTestId("read-aloud-message");
    fireEvent.click(button);
    await waitFor(() => expect(button).toHaveAttribute("data-read-aloud-state", "ready"));
    const request = JSON.parse(mocks.fetch.mock.calls[0][1].body);
    expect(request.profile).toBe("reader");
    expect(request.truncated).toBe(true);
    fireEvent.click(button);
    await waitFor(() => expect(button).toHaveAttribute("data-read-aloud-state", "playing"));
    expect(play).toHaveBeenCalledTimes(2);
    expect(mocks.fetch).toHaveBeenCalledOnce();
  });

  it("plays Realtime WAV samples before the download completes", async () => {
    mocks.cloud = true;
    const samples = new Float32Array(2);
    const start = vi.fn();
    const close = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal(
      "AudioContext",
      class {
        currentTime = 1;
        destination = {};
        resume = vi.fn().mockResolvedValue(undefined);
        close = close;
        createBuffer = () => ({ duration: 2 / 24000, getChannelData: () => samples });
        createBufferSource = () => Object.assign(new EventTarget(), { connect: vi.fn(), start });
      },
    );
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        stream = controller;
      },
    });
    mocks.fetch.mockResolvedValue(new Response(body, { headers: { "Content-Type": "audio/wav" } }));
    const wav = new Uint8Array(48);
    const view = new DataView(wav.buffer);
    wav.set(new TextEncoder().encode("RIFF"));
    wav.set(new TextEncoder().encode("WAVEfmt "), 8);
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, 24000, true);
    view.setUint16(34, 16, true);
    wav.set(new TextEncoder().encode("data"), 36);
    view.setInt16(44, -16384, true);
    view.setInt16(46, 8192, true);

    render(
      <TooltipProvider>
        <ReadAloudButton messageId="streamed" text="Hello" />
      </TooltipProvider>,
    );
    const button = screen.getByTestId("read-aloud-message");
    fireEvent.click(button);
    stream.enqueue(wav.slice(0, 12));
    stream.enqueue(wav.slice(12));
    await waitFor(() => expect(button).toHaveAttribute("data-read-aloud-state", "playing"));
    expect(start).toHaveBeenCalledOnce();
    expect(Array.from(samples)).toEqual([-0.5, 0.25]);
    fireEvent.click(button);
    expect(close).toHaveBeenCalledOnce();
  });

  it("plays before download completes and aborts the request when its owner unmounts", async () => {
    mocks.cloud = true;
    const playSpy = vi.fn().mockResolvedValue(undefined);
    const pauseSpy = vi.fn();
    const revokeSpy = vi.fn();
    vi.stubGlobal(
      "URL",
      class extends URL {
        static override createObjectURL = () => "blob:voice-test";
        static override revokeObjectURL = revokeSpy;
      },
    );
    const appended = vi.fn();
    class AudioBuffer extends EventTarget {
      appendBuffer(data: Uint8Array) {
        appended([...data]);
        queueMicrotask(() => this.dispatchEvent(new Event("updateend")));
      }
    }
    vi.stubGlobal(
      "MediaSource",
      class extends EventTarget {
        static isTypeSupported = (mime: string) => mime === "audio/mpeg";
        readyState = "open";
        addSourceBuffer = () => new AudioBuffer();
      },
    );
    vi.stubGlobal(
      "Audio",
      class {
        play = playSpy;
        pause = pauseSpy;
      },
    );
    const cancel = vi.fn();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new Uint8Array([1, 2, 3]));
      },
      cancel,
    });
    mocks.fetch.mockResolvedValue(
      new Response(body, { headers: { "Content-Type": "audio/mpeg" } }),
    );

    const { unmount } = render(
      <TooltipProvider>
        <ReadAloudButton
          messageId="msg-2"
          text={`All clear.\n\`\`\`\n${"x".repeat(12000)}\n\`\`\``}
        />
      </TooltipProvider>,
    );

    const button = screen.getByTestId("read-aloud-message");
    fireEvent.click(button);
    await waitFor(() => expect(appended).toHaveBeenCalledWith([1, 2, 3]));
    expect(button).toHaveAttribute("data-read-aloud-state", "playing");
    const [url, request] = mocks.fetch.mock.calls[0];
    expect(url).toBe("/v1/voice/tts");
    expect(JSON.parse(request.body).text).toBe("All clear.\nCode block omitted.");
    expect(playSpy).toHaveBeenCalledOnce();

    unmount();
    expect(request.signal.aborted).toBe(true);
    await waitFor(() => expect(cancel).toHaveBeenCalledOnce());
    expect(pauseSpy).toHaveBeenCalledOnce();
    expect(revokeSpy).toHaveBeenCalledWith("blob:voice-test");
  });

  it("transitions suspended AudioContext to ready instead of hanging, then resumes on click", async () => {
    mocks.cloud = true;
    const start = vi.fn();
    let resumeAttempt = 0;
    const contextState = { value: "suspended" };
    vi.stubGlobal(
      "AudioContext",
      class {
        get state() {
          return contextState.value;
        }
        currentTime = 0;
        destination = {};
        resume = vi.fn(() => {
          resumeAttempt += 1;
          if (resumeAttempt === 1) {
            // Simulate autoplay block: never settles outside user gesture.
            return new Promise<void>(() => {});
          }
          contextState.value = "running";
          return Promise.resolve();
        });
        close = vi.fn().mockResolvedValue(undefined);
        createBuffer = () => ({ duration: 2 / 24000, getChannelData: () => new Float32Array(2) });
        createBufferSource = () => Object.assign(new EventTarget(), { connect: vi.fn(), start });
      },
    );

    const wav = new Uint8Array(48);
    const view = new DataView(wav.buffer);
    wav.set(new TextEncoder().encode("RIFF"));
    wav.set(new TextEncoder().encode("WAVEfmt "), 8);
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, 24000, true);
    view.setUint16(34, 16, true);
    wav.set(new TextEncoder().encode("data"), 36);
    view.setInt16(44, 1024, true);
    view.setInt16(46, -1024, true);
    mocks.fetch.mockResolvedValue(new Response(wav, { headers: { "Content-Type": "audio/wav" } }));

    render(
      <TooltipProvider>
        <ReadAloudButton messageId="autoplay-blocked" text="Hello from turn mode." />
      </TooltipProvider>,
    );
    const button = screen.getByTestId("read-aloud-message");
    fireEvent.click(button);
    await waitFor(() => expect(button).toHaveAttribute("data-read-aloud-state", "ready"));
    expect(start).not.toHaveBeenCalled();

    // User clicks Play: resumes inside gesture without a second TTS request.
    fireEvent.click(button);
    await waitFor(() => expect(button).toHaveAttribute("data-read-aloud-state", "playing"));
    expect(start).toHaveBeenCalledOnce();
    expect(mocks.fetch).toHaveBeenCalledOnce();
  });

  it("allows local browser TTS on older 404 servers", () => {
    mocks.olderServer404 = true;
    render(
      <TooltipProvider>
        <ReadAloudButton messageId="legacy" text="Works on older server." />
      </TooltipProvider>,
    );
    const btn = screen.getByTestId("read-aloud-message");
    fireEvent.click(btn);
    expect(speakSpy).toHaveBeenCalledOnce();
    expect(btn).toHaveAttribute("data-read-aloud-state", "playing");
  });

  it("hides ReadAloudButton when voice capabilities report enabled === false", () => {
    mocks.voiceEnabled = false;
    const { container } = render(
      <TooltipProvider>
        <ReadAloudButton messageId="disabled" text="Should be hidden." />
      </TooltipProvider>,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("does not play audio if the active voice scope changes while /v1/voice/tts is in flight", async () => {
    mocks.cloud = true;
    const playSpy = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal(
      "Audio",
      class {
        play = playSpy;
        pause = vi.fn();
      },
    );
    vi.stubGlobal("MediaSource", undefined);
    vi.stubGlobal("AudioContext", undefined);
    vi.stubGlobal(
      "URL",
      class extends URL {
        static override createObjectURL = () => "blob:voice-scope";
        static override revokeObjectURL = vi.fn();
      },
    );

    let resolveFetch!: (res: Response) => void;
    mocks.fetch.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolveFetch = resolve;
        }),
    );

    render(
      <TooltipProvider>
        <ReadAloudButton messageId="scope-switch" text="Cross-host reply." />
      </TooltipProvider>,
    );
    const btn = screen.getByTestId("read-aloud-message");
    fireEvent.click(btn);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledOnce());

    // Switch host/account before response resolves.
    mocks.scope = "other-host";
    resolveFetch(new Response("ID3", { headers: { "Content-Type": "audio/mpeg" } }));
    await waitFor(() => expect(btn).toHaveAttribute("data-read-aloud-state", "idle"));
    expect(playSpy).not.toHaveBeenCalled();
  });

  it("matches Android underscore locale tags, keeps stable ARIA name, and isolates per-message re-renders", () => {
    const underscoreLang = navigator.language.replace("-", "_");
    const androidLocalVoice = { lang: underscoreLang, localService: true };
    getVoices.mockReturnValue([androidLocalVoice]);
    const siblingRenders = vi.fn();

    render(
      <TooltipProvider>
        <ReadAloudButton messageId="msg-a" text="First reply." />
        <Profiler id="sibling" onRender={siblingRenders}>
          <ReadAloudButton messageId="msg-b" text="Second reply." />
        </Profiler>
      </TooltipProvider>,
    );

    const buttons = screen.getAllByRole("button", { name: "Read aloud" });
    expect(buttons).toHaveLength(2);
    siblingRenders.mockClear();

    fireEvent.click(buttons[0]);
    expect(speakSpy).toHaveBeenCalledOnce();
    expect(speakSpy.mock.calls[0][0].voice).toBe(androidLocalVoice);
    // Stable accessible name + aria-pressed avoids "Stop reading aloud, pressed" double negation.
    expect(buttons[0]).toHaveAccessibleName("Read aloud");
    expect(buttons[0]).toHaveAttribute("aria-pressed", "true");
    // Sibling bubble did not re-render when msg-a started playing.
    expect(siblingRenders).not.toHaveBeenCalled();
  });

  it("falls back to HTMLAudioElement when audio/wav header is not PCM16 mono", async () => {
    mocks.cloud = true;
    const playSpy = vi.fn().mockResolvedValue(undefined);
    const contextClose = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal(
      "AudioContext",
      class {
        state = "running";
        currentTime = 0;
        destination = {};
        resume = vi.fn().mockResolvedValue(undefined);
        close = contextClose;
      },
    );
    vi.stubGlobal("MediaSource", undefined);
    vi.stubGlobal(
      "Audio",
      class {
        play = playSpy;
        pause = vi.fn();
      },
    );
    vi.stubGlobal(
      "URL",
      class extends URL {
        static override createObjectURL = () => "blob:wav-fallback";
        static override revokeObjectURL = vi.fn();
      },
    );

    // Stereo WAV header (channels = 2): not streamable PCM16 mono, should fall back cleanly.
    const stereoWav = new Uint8Array(48);
    const view = new DataView(stereoWav.buffer);
    stereoWav.set(new TextEncoder().encode("RIFF"));
    stereoWav.set(new TextEncoder().encode("WAVEfmt "), 8);
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 2, true);
    view.setUint32(24, 44100, true);
    view.setUint16(34, 16, true);
    stereoWav.set(new TextEncoder().encode("data"), 36);
    mocks.fetch.mockResolvedValue(
      new Response(stereoWav, { headers: { "Content-Type": "audio/wav" } }),
    );

    render(
      <TooltipProvider>
        <ReadAloudButton messageId="stereo-wav" text="Stereo fallback." />
      </TooltipProvider>,
    );
    const btn = screen.getByTestId("read-aloud-message");
    fireEvent.click(btn);
    await waitFor(() => expect(btn).toHaveAttribute("data-read-aloud-state", "playing"));
    expect(contextClose).toHaveBeenCalledOnce();
    expect(playSpy).toHaveBeenCalledOnce();
  });
});
