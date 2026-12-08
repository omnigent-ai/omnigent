import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as HostModule from "@/lib/host";
import { SettingsVoiceSection } from "./SettingsVoiceSection";
import {
  DEFAULT_VOICE_PREFERENCES,
  readVoicePreferences,
  resetVoicePreferencesCache,
} from "@/lib/voicePreferences";

const mocks = vi.hoisted(() => ({
  hostFetch: vi.fn(),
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
          id: "local",
          label: "Local / Browser (Default)",
          transcription: { provider: "auto" },
          synthesis: { provider: "browser" },
        },
      ],
      transcription_providers: [
        {
          id: "browser",
          label: "Browser Web Speech",
          roles: ["transcription"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "Browser speech service",
          streaming: true,
          models: [],
          default_model: null,
          voices: [],
          default_voice: null,
          supports_language: true,
          supports_keyterms: false,
          supports_speed: false,
        },
        {
          id: "sherpa",
          label: "Local Server (Sherpa)",
          roles: ["transcription"],
          available: false,
          unavailable_reason: "models_missing",
          external_data: false,
          data_destination: "Local Omnigent server",
          streaming: true,
          models: [],
          default_model: null,
          voices: [],
          default_voice: null,
          supports_language: false,
          supports_keyterms: false,
          supports_speed: false,
        },
        {
          id: "openai",
          label: "OpenAI Realtime Transcription",
          roles: ["transcription"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI API",
          streaming: true,
          models: ["gpt-live-transcribe", "gpt-4o-transcribe"],
          default_model: "gpt-live-transcribe",
          voices: [],
          default_voice: null,
          supports_language: true,
          supports_keyterms: true,
          supports_speed: false,
          credential_source: "env" as const,
          can_manage_credentials: true,
        },
        {
          id: "elevenlabs",
          label: "ElevenLabs Scribe Realtime",
          roles: ["transcription"],
          available: false,
          unavailable_reason: "api_key_missing",
          external_data: true,
          data_destination: "ElevenLabs API",
          streaming: true,
          models: ["scribe_v3_live"],
          default_model: "scribe_v3_live",
          voices: [],
          default_voice: null,
          supports_language: true,
          supports_keyterms: true,
          supports_speed: false,
          credential_source: "none" as const,
          can_manage_credentials: true,
        },
      ],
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
        {
          id: "elevenlabs",
          label: "ElevenLabs Streaming TTS",
          roles: ["synthesis"],
          available: false,
          unavailable_reason: "api_key_missing",
          external_data: true,
          data_destination: "ElevenLabs API",
          streaming: true,
          models: ["eleven_flash_v2_5"],
          default_model: "eleven_flash_v2_5",
          voices: [{ id: "EXAVITQu4vr4xnSDxMaL", label: "Sarah" }],
          default_voice: "EXAVITQu4vr4xnSDxMaL",
          supports_language: false,
          supports_keyterms: false,
          supports_speed: true,
        },
      ],
    },
  },
}));

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => mocks.serverInfo,
}));

vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  hostFetch: mocks.hostFetch,
}));

describe("SettingsVoiceSection", () => {
  beforeEach(() => {
    window.localStorage?.clear?.();
    resetVoicePreferencesCache();
    mocks.hostFetch.mockReset();
    let settings = { ...DEFAULT_VOICE_PREFERENCES, stt_profile: "custom", stt_provider: "openai" };
    mocks.hostFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => mocks.serverInfo.voice };
      }
      if (path === "/v1/settings/voice" && init?.method === "PUT") {
        settings = { ...settings, ...JSON.parse(String(init.body)) };
        return { ok: true, json: async () => settings };
      }
      if (path === "/v1/settings/voice") {
        return { ok: true, json: async () => settings };
      }
      return { ok: false, status: 404 };
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("displays server provider readiness and saves cloud opt-in and keyterms", async () => {
    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    expect(await screen.findByTestId("voice-provider-status-openai")).toHaveTextContent("Ready");
    expect(screen.getByTestId("voice-provider-status-elevenlabs")).toHaveTextContent(
      "Set ELEVENLABS_API_KEY on the server",
    );

    const optInSwitch = screen.getByTestId("voice-cloud-opt-in-switch");
    fireEvent.click(optInSwitch);

    const keytermsInput = screen.getByTestId("voice-stt-keyterms-input");
    fireEvent.change(keytermsInput, { target: { value: "Omnigent, Keel, pytest" } });
    fireEvent.blur(keytermsInput);

    await waitFor(() => {
      const saved = readVoicePreferences();
      expect(saved.cloud_opt_in).toBe(true);
      expect(saved.stt_keyterms).toEqual(["Omnigent", "Keel", "pytest"]);
    });
    const updates = mocks.hostFetch.mock.calls.filter(
      ([path, init]) => path === "/v1/settings/voice" && init?.method === "PUT",
    );
    expect(updates.map(([, init]) => JSON.parse(String(init.body)))).toEqual([
      { cloud_opt_in: true },
      { stt_keyterms: ["Omnigent", "Keel", "pytest"] },
    ]);
  });

  it("uses current profile values until each role explicitly switches to Custom", async () => {
    const profile = {
      id: "approved",
      label: "Approved",
      transcription: { provider: "sherpa" },
      synthesis: { provider: "openai", voice: "coral", speed: 1.15 },
    };
    let saved = {
      ...DEFAULT_VOICE_PREFERENCES,
      stt_profile: profile.id,
      tts_profile: profile.id,
      tts_speed: 0.75,
      tts_voice: "outdated",
      stt_provider: "sherpa",
      tts_provider: "openai",
    };
    const caps = { ...mocks.serverInfo.voice, profiles: [profile] };
    mocks.hostFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/v1/voice/capabilities") return Response.json(caps);
      if (init?.method === "PUT") saved = { ...saved, ...JSON.parse(String(init.body)) };
      return Response.json(saved);
    });
    render(
      <MemoryRouter>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );
    const voice = await screen.findByTestId("voice-tts-voice-select");
    expect(voice).toHaveTextContent("Coral");
    expect(voice).toBeDisabled();
    expect(screen.queryByTestId("voice-stt-language-input")).toBeNull();
    expect(screen.queryByTestId("voice-stt-keyterms-input")).toBeNull();
    const speed = screen.getByTestId("voice-tts-speed-select");
    expect(speed).toHaveTextContent("1.15");
    expect(speed).toBeDisabled();
    fireEvent.click(screen.getByTestId("voice-tts-custom"));
    await waitFor(() => expect(saved.tts_profile).toBe("custom"));
    expect(speed).toBeEnabled();
    expect(saved).toMatchObject({ stt_profile: "approved", tts_speed: 1.15, tts_voice: "coral" });
  });

  it("applies single-role presets independently", async () => {
    const profiles = [
      { id: "mic", label: "Dictation preset", transcription: { provider: "sherpa" } },
      { id: "reader", label: "Speech preset", synthesis: { provider: "openai" } },
    ];
    let saved = { ...DEFAULT_VOICE_PREFERENCES };
    mocks.hostFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/v1/voice/capabilities")
        return Response.json({ ...mocks.serverInfo.voice, profiles });
      if (init?.method === "PUT") saved = { ...saved, ...JSON.parse(String(init.body)) };
      return Response.json(saved);
    });
    render(
      <MemoryRouter>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );
    for (const profile of profiles) {
      // oxlint-disable-next-line no-await-in-loop -- Each selection uses the same control.
      const select = await screen.findByTestId("voice-profile-select");
      fireEvent.keyDown(select, { key: "Enter" });
      // oxlint-disable-next-line no-await-in-loop -- Wait for the open menu.
      fireEvent.click(await screen.findByRole("option", { name: profile.label }));
      // oxlint-disable-next-line no-await-in-loop -- Finish saving before the next selection.
      await waitFor(() => expect([saved.stt_profile, saved.tts_profile]).toContain(profile.id));
    }
    expect(saved).toMatchObject({
      stt_profile: "mic",
      stt_provider: "sherpa",
      tts_profile: "reader",
      tts_provider: "openai",
    });
  });

  it("lets the operator delete a stored key while a configured key takes precedence", async () => {
    const caps = {
      ...mocks.serverInfo.voice,
      transcription_providers: mocks.serverInfo.voice.transcription_providers.map((provider) =>
        provider.id === "openai"
          ? { ...provider, credential_source: "config", has_stored_credential: true }
          : provider,
      ),
    };
    mocks.hostFetch.mockImplementation(async (path: string) =>
      Response.json(path === "/v1/voice/capabilities" ? caps : DEFAULT_VOICE_PREFERENCES),
    );
    render(
      <MemoryRouter>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId("voice-api-key-configure-openai")).toBeDisabled();
    expect(screen.getByTestId("voice-api-key-remove-openai")).toBeEnabled();
  });

  it("saves and removes a write-only provider API key in Settings without reload", async () => {
    const withElevenLabsReady = {
      ...mocks.serverInfo.voice,
      transcription_providers: mocks.serverInfo.voice.transcription_providers.map((p) =>
        p.id === "elevenlabs"
          ? {
              ...p,
              available: true,
              unavailable_reason: null,
              credential_source: "keychain" as const,
              has_stored_credential: true,
            }
          : p,
      ),
      synthesis_providers: mocks.serverInfo.voice.synthesis_providers.map((p) =>
        p.id === "elevenlabs"
          ? {
              ...p,
              available: true,
              unavailable_reason: null,
              credential_source: "keychain" as const,
              has_stored_credential: true,
            }
          : p,
      ),
    };

    mocks.hostFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/v1/voice/providers/elevenlabs/credential" && init?.method === "PUT") {
        return { ok: true, json: async () => withElevenLabsReady };
      }
      if (path === "/v1/voice/providers/elevenlabs/credential" && init?.method === "DELETE") {
        return { ok: true, json: async () => mocks.serverInfo.voice };
      }
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => mocks.serverInfo.voice };
      }
      if (path === "/v1/settings/voice") {
        return { ok: true, json: async () => DEFAULT_VOICE_PREFERENCES };
      }
      return { ok: false, status: 404 };
    });

    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByTestId("voice-api-key-configure-elevenlabs"));
    fireEvent.change(screen.getByTestId("voice-api-key-input-elevenlabs"), {
      target: { value: "sk_elevenlabs_secret_123456" },
    });
    fireEvent.click(screen.getByTestId("voice-api-key-save-elevenlabs"));

    await waitFor(() => {
      expect(screen.getByTestId("voice-provider-status-elevenlabs")).toHaveTextContent("Ready");
      expect(screen.getByTestId("voice-provider-status-elevenlabs")).toHaveTextContent(
        "Saved in server secret store",
      );
    });

    fireEvent.click(screen.getByTestId("voice-api-key-remove-elevenlabs"));
    await waitFor(() => {
      expect(screen.getByTestId("voice-provider-status-elevenlabs")).toHaveTextContent(
        "Unavailable",
      );
    });
  });

  it("distinguishes unsupported 404 servers from local-only policy and disables Live mode", async () => {
    mocks.hostFetch.mockResolvedValue({ ok: false, status: 404 });

    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    expect(await screen.findByTestId("voice-config-unsupported")).toHaveTextContent(
      "does not support server-managed voice settings",
    );
    expect(screen.queryByTestId("voice-local-only-policy-notice")).toBeNull();
    expect(screen.queryByTestId("voice-config-error")).toBeNull();
    expect(screen.getByTestId("voice-conversation-mode-select")).toBeDisabled();
  });

  it("shows a retryable error banner on transient 5xx load failures and recovers on Retry", async () => {
    let fail = true;
    mocks.hostFetch.mockImplementation(async (path: string) => {
      if (fail) return { ok: false, status: 503 };
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => mocks.serverInfo.voice };
      }
      return { ok: true, json: async () => DEFAULT_VOICE_PREFERENCES };
    });

    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    const errorBanner = await screen.findByTestId("voice-config-error");
    expect(errorBanner).toHaveAttribute("role", "alert");
    expect(screen.queryByTestId("voice-local-only-policy-notice")).toBeNull();

    fail = false;
    fireEvent.click(screen.getByTestId("voice-config-retry"));

    expect(await screen.findByTestId("voice-provider-status-openai")).toHaveTextContent("Ready");
    expect(screen.queryByTestId("voice-config-error")).toBeNull();
  });

  it("renders accessible labels, partial role unavailability reasons, and invalid custom ID feedback", async () => {
    const caps = {
      ...mocks.serverInfo.voice,
      profiles: [
        ...mocks.serverInfo.voice.profiles,
        {
          id: "studio",
          label: "Studio Cloud",
          transcription: { provider: "openai" },
          synthesis: { provider: "openai" },
        },
      ],
      transcription_providers: mocks.serverInfo.voice.transcription_providers.map((p) =>
        p.id === "openai"
          ? {
              ...p,
              available: false,
              unavailable_reason: "provider_disabled",
              allows_custom_models: true,
            }
          : p,
      ),
      synthesis_providers: mocks.serverInfo.voice.synthesis_providers.map((p) =>
        p.id === "openai" ? { ...p, allows_custom_models: true, allows_custom_voices: true } : p,
      ),
    };
    const settings = {
      ...DEFAULT_VOICE_PREFERENCES,
      stt_profile: "custom",
      stt_provider: "openai",
      stt_model: "custom-model-1",
    };
    mocks.hostFetch.mockImplementation(async (path: string) => {
      if (path === "/v1/voice/capabilities") return Response.json(caps);
      return Response.json(settings);
    });

    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    // Partial unavailability: OpenAI synthesis is ready, dictation is unavailable with explicit reason.
    const openaiCard = await screen.findByTestId("voice-provider-status-openai");
    expect(openaiCard).toHaveTextContent("Ready");
    expect(openaiCard).toHaveTextContent(
      "Dictation unavailable: This voice provider is disabled on the server.",
    );

    // Profile select has an accessible label.
    expect(screen.getByTestId("voice-profile-select")).toHaveAttribute(
      "aria-label",
      "Server voice profile",
    );

    // API key input uses descriptor label in aria-label.
    fireEvent.click(screen.getByTestId("voice-api-key-configure-elevenlabs"));
    expect(screen.getByTestId("voice-api-key-input-elevenlabs")).toHaveAttribute(
      "aria-label",
      "ElevenLabs Scribe Realtime API key",
    );

    // Custom model input has aria-label and shows inline validation error for invalid IDs.
    const customInput = screen.getByTestId("voice-stt-model-custom-input");
    expect(customInput).toHaveAttribute("aria-label", "Custom dictation model ID");
    fireEvent.change(customInput, { target: { value: "bad model id!" } });
    fireEvent.blur(customInput);
    const errorAlert = await screen.findByTestId("voice-stt-model-custom-input-error");
    expect(errorAlert).toHaveAttribute("role", "alert");
    expect(customInput).toHaveAttribute("aria-invalid", "true");
  });

  it("does not show a spurious load error toast when clicking Refresh while a save is in flight", async () => {
    const toastErrorSpy = vi.spyOn(toast, "error");
    let finishSave!: (res: Response) => void;
    const settings = {
      ...DEFAULT_VOICE_PREFERENCES,
      stt_profile: "custom",
      stt_provider: "openai",
    };
    mocks.hostFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => mocks.serverInfo.voice };
      }
      if (path === "/v1/settings/voice" && init?.method === "PUT") {
        return new Promise((resolve) => {
          finishSave = resolve;
        });
      }
      return { ok: true, json: async () => settings };
    });

    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    await screen.findByTestId("voice-provider-status-openai");
    fireEvent.click(screen.getByTestId("voice-cloud-opt-in-switch"));
    fireEvent.click(screen.getByTestId("voice-refresh-capabilities"));

    await waitFor(() => expect(screen.getByTestId("voice-refresh-capabilities")).toBeEnabled());
    expect(toastErrorSpy).not.toHaveBeenCalledWith("Could not load voice settings.");

    finishSave(Response.json({ ...settings, cloud_opt_in: true }));
    toastErrorSpy.mockRestore();
  });

  it("saves optional live voice style instructions on blur, resets whitespace, and saves on Cmd/Ctrl+Enter", async () => {
    const savedPatches: Record<string, unknown>[] = [];
    const capsWithLive = {
      ...mocks.serverInfo.voice,
      custom_cloud_allowed: true,
      conversation_providers: [
        {
          id: "openai-live",
          label: "OpenAI Realtime (WebRTC + Sideband)",
          roles: ["conversation"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI Realtime WebRTC + server sideband",
          streaming: true,
          models: ["gpt-realtime"],
          default_model: "gpt-realtime",
          voices: [{ id: "coral", label: "Coral" }],
          default_voice: "coral",
          supports_language: false,
          supports_keyterms: false,
          supports_speed: false,
        },
      ],
    };

    mocks.hostFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => capsWithLive };
      }
      if (path === "/v1/settings/voice" && init?.method === "PUT") {
        const patch = JSON.parse(String(init.body)) as Record<string, unknown>;
        savedPatches.push(patch);
        return { ok: true, json: async () => ({ ...DEFAULT_VOICE_PREFERENCES, ...patch }) };
      }
      if (path === "/v1/settings/voice") {
        return { ok: true, json: async () => DEFAULT_VOICE_PREFERENCES };
      }
      return { ok: false, status: 404 };
    });

    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    const input = await screen.findByTestId("voice-conversation-instructions-input");
    // Whitespace-only text resets to empty string on blur without saving a no-op null patch.
    fireEvent.change(input, { target: { value: "   \u0007  " } });
    fireEvent.blur(input);
    expect(input).toHaveValue("");
    expect(savedPatches).toEqual([]);

    // Cmd/Ctrl+Enter saves immediately.
    fireEvent.change(input, { target: { value: "  Keep updates to one sentence.  " } });
    fireEvent.keyDown(input, { key: "Enter", metaKey: true });

    await waitFor(() => {
      expect(savedPatches).toContainEqual({
        conversation_instructions: "Keep updates to one sentence.",
      });
    });
    expect(input).toHaveValue("Keep updates to one sentence.");
  });

  it("shows unavailable live provider in status grid, disables Live option, and warns on live cloud opt-in", async () => {
    const capsWithUnavailableLive = {
      ...mocks.serverInfo.voice,
      custom_cloud_allowed: true,
      conversation_providers: [
        {
          id: "openai-live",
          label: "OpenAI Realtime (WebRTC + Sideband)",
          roles: ["conversation"],
          available: false,
          unavailable_reason: "api_key_missing",
          external_data: true,
          data_destination: "OpenAI Realtime WebRTC + server sideband",
          streaming: true,
          models: ["gpt-realtime"],
          default_model: "gpt-realtime",
          voices: [{ id: "coral", label: "Coral" }],
          default_voice: "coral",
          supports_language: false,
          supports_keyterms: false,
          supports_speed: false,
        },
      ],
    };

    mocks.hostFetch.mockImplementation(async (path: string) => {
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => capsWithUnavailableLive };
      }
      if (path === "/v1/settings/voice") {
        return {
          ok: true,
          json: async () => ({
            ...DEFAULT_VOICE_PREFERENCES,
            conversation_mode: "live",
            cloud_opt_in: false,
          }),
        };
      }
      return { ok: false, status: 404 };
    });

    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    const liveCard = await screen.findByTestId("voice-provider-status-openai-live");
    expect(liveCard).toHaveTextContent("Unavailable");
    expect(liveCard).toHaveTextContent("Set OPENAI_API_KEY on the server");

    // Cloud opt-in warning banner appears when conversation_mode === "live" even if STT/TTS are local.
    expect(screen.getByTestId("voice-cloud-opt-in-warning")).toBeInTheDocument();

    // Opening conversation mode select shows Live option disabled.
    const modeSelect = screen.getByTestId("voice-conversation-mode-select");
    fireEvent.keyDown(modeSelect, { key: "Enter" });
    const liveOption = await screen.findByRole("option", {
      name: /Live \(OpenAI Realtime WebRTC\)/i,
    });
    expect(liveOption).toHaveAttribute("aria-disabled", "true");
  });

  it("displays and saves a custom live model ID when provider allows custom models", async () => {
    const savedPatches: Record<string, unknown>[] = [];
    const capsWithCustomLive = {
      ...mocks.serverInfo.voice,
      custom_cloud_allowed: true,
      conversation_providers: [
        {
          id: "openai-live",
          label: "OpenAI Realtime (WebRTC + Sideband)",
          roles: ["conversation"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI Realtime WebRTC + server sideband",
          streaming: true,
          models: ["gpt-realtime"],
          default_model: "gpt-realtime",
          allows_custom_models: true,
          voices: [{ id: "coral", label: "Coral" }],
          default_voice: "coral",
          allows_custom_voices: true,
          supports_language: false,
          supports_keyterms: false,
          supports_speed: false,
        },
      ],
    };

    mocks.hostFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => capsWithCustomLive };
      }
      if (path === "/v1/settings/voice" && init?.method === "PUT") {
        const patch = JSON.parse(String(init.body)) as Record<string, unknown>;
        savedPatches.push(patch);
        return { ok: true, json: async () => ({ ...DEFAULT_VOICE_PREFERENCES, ...patch }) };
      }
      if (path === "/v1/settings/voice") {
        return {
          ok: true,
          json: async () => ({
            ...DEFAULT_VOICE_PREFERENCES,
            conversation_model: "gpt-realtime-2099",
          }),
        };
      }
      return { ok: false, status: 404 };
    });

    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    const customInput = await screen.findByTestId("voice-conversation-model-custom-input");
    fireEvent.change(customInput, { target: { value: "gpt-realtime-next" } });
    fireEvent.blur(customInput);

    await waitFor(() => {
      expect(savedPatches).toContainEqual({ conversation_model: "gpt-realtime-next" });
    });
  });

  it("saves Live dispatch preference when live_auto_dispatch_allowed is true and disables Auto-dispatch when false", async () => {
    const savedPatches: Record<string, unknown>[] = [];
    const capsAllowed = {
      ...mocks.serverInfo.voice,
      live_auto_dispatch_allowed: true,
    };
    let currentSettings = { ...DEFAULT_VOICE_PREFERENCES };
    mocks.hostFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => capsAllowed };
      }
      if (path === "/v1/settings/voice" && init?.method === "PUT") {
        const patch = JSON.parse(String(init.body)) as Record<string, unknown>;
        savedPatches.push(patch);
        currentSettings = { ...currentSettings, ...patch };
        return { ok: true, json: async () => currentSettings };
      }
      if (path === "/v1/settings/voice") {
        return { ok: true, json: async () => currentSettings };
      }
      return { ok: false, status: 404 };
    });

    const { unmount } = render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    const dispatchSelect = await screen.findByTestId("voice-conversation-live-dispatch-select");
    expect(dispatchSelect).toHaveTextContent("Confirm before dispatch");
    expect(screen.queryByTestId("voice-live-dispatch-policy-notice")).toBeNull();

    fireEvent.keyDown(dispatchSelect, { key: "Enter" });
    const autoOption = await screen.findByRole("option", { name: "Auto-dispatch turns" });
    expect(autoOption).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(autoOption);

    await waitFor(() => {
      expect(savedPatches).toContainEqual({ conversation_live_dispatch: "auto" });
    });

    unmount();
    resetVoicePreferencesCache();

    // When server policy disallows auto-dispatch, the Auto-dispatch option is disabled with inline notice.
    const capsDisallowed = {
      ...mocks.serverInfo.voice,
      live_auto_dispatch_allowed: false,
    };
    mocks.hostFetch.mockImplementation(async (path: string) => {
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => capsDisallowed };
      }
      if (path === "/v1/settings/voice") {
        return { ok: true, json: async () => DEFAULT_VOICE_PREFERENCES };
      }
      return { ok: false, status: 404 };
    });

    render(
      <MemoryRouter initialEntries={["/settings/voice"]}>
        <SettingsVoiceSection />
      </MemoryRouter>,
    );

    expect(await screen.findByTestId("voice-live-dispatch-policy-notice")).toHaveTextContent(
      "Disabled by server policy",
    );
    const blockedSelect = screen.getByTestId("voice-conversation-live-dispatch-select");
    fireEvent.keyDown(blockedSelect, { key: "Enter" });
    const disabledAutoOption = await screen.findByRole("option", {
      name: /Auto-dispatch turns \(Disabled by server policy\)/i,
    });
    expect(disabledAutoOption).toHaveAttribute("aria-disabled", "true");
  });
});
