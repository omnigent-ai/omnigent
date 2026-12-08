import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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
  const preferences = () => ({
    ...original.DEFAULT_VOICE_PREFERENCES,
    stt_language: "ja",
    tts_profile: mocks.cloud ? mocks.ttsProfile : "local",
    tts_provider: mocks.cloud ? "openai" : "browser",
    cloud_opt_in: mocks.cloud,
  });
  return {
    ...original,
    useVoiceScope: () => "test",
    voiceScopeKey: () => "test",
    useLiveVoiceCapabilities: () => mocks.serverInfo.voice,
    useVoicePreferences: preferences,
    confirmedVoiceSettings: () =>
      mocks.ready ? { preferences: preferences(), capabilities: mocks.serverInfo.voice } : null,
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
});
