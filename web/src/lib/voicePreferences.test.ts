import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { parseVoiceCapabilities, type VoiceCapabilities } from "./capabilities";
import { buildDictationUrl } from "./dictation";
import * as identity from "./identity";
import * as host from "./host";
import {
  DEFAULT_VOICE_PREFERENCES,
  buildDictationStartOptions,
  confirmedVoiceSettings,
  fetchVoiceCapabilities,
  fetchVoiceSettings,
  formatConversationFooterSummary,
  getVoiceConfigStatus,
  isCloudVoiceProvider,
  normalizeVoicePreferences,
  parseServerPreferences,
  readVoicePreferences,
  resetVoicePreferencesCache,
  resolveEffectiveConversation,
  resolveEffectiveStt,
  resolveEffectiveTts,
  resolveLiveAutoDispatchAllowed,
  sanitizeTextForSpeech,
  saveVoiceSettings,
} from "./voicePreferences";

const SAMPLE_CAPS: VoiceCapabilities = {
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
      models: ["scribe_v3_live", "scribe_v2_realtime"],
      default_model: "scribe_v3_live",
      voices: [],
      default_voice: null,
      supports_language: true,
      supports_keyterms: true,
      supports_speed: false,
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
      voices: [
        { id: "coral", label: "Coral" },
        { id: "cedar", label: "Cedar" },
      ],
      default_voice: "coral",
      supports_language: false,
      supports_keyterms: false,
      supports_speed: true,
    },
  ],
};

beforeEach(() => {
  window.localStorage?.clear?.();
  resetVoicePreferencesCache();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.localStorage?.clear?.();
  resetVoicePreferencesCache();
});

describe("voicePreferences provider resolution", () => {
  it("preserves local/browser defaults without cloud calls", () => {
    const stt = resolveEffectiveStt(DEFAULT_VOICE_PREFERENCES, SAMPLE_CAPS);
    expect(stt.provider).toBe("auto");
    expect(stt.isCloud).toBe(false);
    expect(stt.blockedReason).toBeNull();

    const tts = resolveEffectiveTts(DEFAULT_VOICE_PREFERENCES, SAMPLE_CAPS);
    expect(tts.provider).toBe("browser");
    expect(tts.isCloud).toBe(false);
    expect(tts.blockedReason).toBeNull();
  });

  it("blocks cloud STT and TTS until explicit cloud_opt_in is enabled", () => {
    const prefs = normalizeVoicePreferences({
      ...DEFAULT_VOICE_PREFERENCES,
      stt_profile: "custom",
      tts_profile: "custom",
      stt_provider: "openai",
      tts_provider: "openai",
      cloud_opt_in: false,
    });

    const stt = resolveEffectiveStt(prefs, SAMPLE_CAPS);
    expect(stt.isCloud).toBe(true);
    expect(stt.blockedReason).toContain("cloud voice opt-in");

    const tts = resolveEffectiveTts(prefs, SAMPLE_CAPS);
    expect(tts.isCloud).toBe(true);
    expect(tts.blockedReason).toContain("cloud voice opt-in");
  });

  it("resolves OpenAI STT/TTS cleanly once opted in and fails closed for missing ElevenLabs key", () => {
    const openaiPrefs = normalizeVoicePreferences({
      ...DEFAULT_VOICE_PREFERENCES,
      stt_profile: "custom",
      tts_profile: "custom",
      stt_provider: "openai",
      stt_model: "gpt-live-transcribe",
      stt_keyterms: ["Omnigent", "Keel"],
      tts_provider: "openai",
      tts_voice: "cedar",
      cloud_opt_in: true,
    });
    const stt = resolveEffectiveStt(openaiPrefs, SAMPLE_CAPS);
    expect(stt.blockedReason).toBeNull();
    expect(stt.provider).toBe("openai");
    expect(stt.model).toBe("gpt-live-transcribe");

    const tts = resolveEffectiveTts(openaiPrefs, SAMPLE_CAPS);
    expect(tts.blockedReason).toBeNull();
    expect(tts.voice).toBe("cedar");
    expect(tts.model).toBe("gpt-realtime-2.1-mini");

    const elPrefs = {
      ...openaiPrefs,
      stt_provider: "elevenlabs",
    };
    const elStt = resolveEffectiveStt(elPrefs, SAMPLE_CAPS);
    expect(elStt.blockedReason).toContain("ELEVENLABS_API_KEY");
  });
});

describe("voice policy and role bindings", () => {
  it("honors a disabled voice capability for auto and browser selections", () => {
    const caps = { ...SAMPLE_CAPS, enabled: false };
    for (const provider of ["auto", "browser"]) {
      expect(
        resolveEffectiveStt({ ...DEFAULT_VOICE_PREFERENCES, stt_provider: provider }, caps)
          .blockedReason,
      ).toContain("disabled");
    }
    expect(resolveEffectiveTts(DEFAULT_VOICE_PREFERENCES, caps).blockedReason).toContain(
      "disabled",
    );
    expect(resolveEffectiveTts(DEFAULT_VOICE_PREFERENCES, null).blockedReason).toBeNull();
  });

  it("requires reselection when either named destination changes or disappears", () => {
    const prefs = { ...DEFAULT_VOICE_PREFERENCES, cloud_opt_in: true };
    const caps = {
      ...SAMPLE_CAPS,
      profiles: [
        {
          id: "local",
          label: "Reconfigured",
          transcription: { provider: "elevenlabs" },
          synthesis: { provider: "openai" },
        },
      ],
    };
    expect(resolveEffectiveStt(prefs, caps)).toMatchObject({
      provider: "auto",
      blockedReason: expect.stringContaining("Select"),
    });
    expect(resolveEffectiveTts(prefs, caps)).toMatchObject({
      provider: "browser",
      blockedReason: expect.stringContaining("Select"),
    });
    const cloud = { ...prefs, stt_provider: "openai", tts_provider: "elevenlabs" };
    expect(resolveEffectiveStt(cloud, { ...caps, profiles: [] }).blockedReason).toContain("Select");
    expect(resolveEffectiveTts(cloud, { ...caps, profiles: [] }).blockedReason).toContain("Select");
  });
  it("keeps a legacy named dictation role when the read-aloud role becomes custom", () => {
    const prefs = normalizeVoicePreferences({
      profile: "manual",
      tts_profile: "custom",
      stt_provider: "openai",
      tts_provider: "openai",
      cloud_opt_in: true,
    });
    const caps = {
      ...SAMPLE_CAPS,
      custom_cloud_allowed: false,
      profiles: [
        {
          id: "manual",
          label: "Manual",
          transcription: { provider: "openai", turn_detection: "manual" },
          synthesis: null,
        },
      ],
    };
    expect(prefs.stt_profile).toBe("manual");
    expect(resolveEffectiveStt(prefs, caps).blockedReason).toBeNull();
    expect(resolveEffectiveTts(prefs, caps).blockedReason).toContain("server-authorized");
  });

  it.each([
    [2, 1.2],
    [0.5, 0.7],
    [1.1, 1.1],
  ])("reports the effective ElevenLabs speed for %s", (speed, expected) => {
    const prefs = {
      ...DEFAULT_VOICE_PREFERENCES,
      tts_profile: "custom",
      tts_provider: "elevenlabs",
      tts_speed: speed,
    };
    expect(resolveEffectiveTts(prefs, SAMPLE_CAPS).speed).toBe(expected);
  });
});

describe("authenticated voice settings", () => {
  it("loads the current account before applying cloud consent", async () => {
    const previous = { ...DEFAULT_VOICE_PREFERENCES, cloud_opt_in: true, stt_provider: "openai" };
    vi.stubGlobal("localStorage", {
      getItem: (key: string) =>
        key === "omnigent.voice.preferences.v1" ? JSON.stringify(previous) : null,
    });
    const get = vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(previous));
    expect(readVoicePreferences().cloud_opt_in).toBe(false);
    await fetchVoiceSettings();
    expect(readVoicePreferences().cloud_opt_in).toBe(true);
    resetVoicePreferencesCache();
    get.mockResolvedValue(Response.json(DEFAULT_VOICE_PREFERENCES));
    expect(readVoicePreferences().cloud_opt_in).toBe(false);
    await fetchVoiceSettings();
    expect(readVoicePreferences().stt_provider).toBe("auto");
  });

  it.each(["server", "viewer", "mount"])(
    "isolates loaded consent and queued saves on a %s change",
    async (change) => {
      const server = vi.spyOn(host, "getOmnigentServerIdentity").mockReturnValue("server-a");
      const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("viewer-a");
      const generation = vi.spyOn(host, "getOmnigentHostGeneration").mockReturnValue(1);
      const optedIn = { ...DEFAULT_VOICE_PREFERENCES, cloud_opt_in: true };
      let finish!: (res: Response) => void;
      const fetch = vi
        .spyOn(identity, "authenticatedFetch")
        .mockResolvedValueOnce(Response.json(optedIn))
        .mockImplementationOnce(
          () =>
            new Promise((resolve) => {
              finish = resolve;
            }),
        );
      await fetchVoiceSettings();
      expect(readVoicePreferences().cloud_opt_in).toBe(true);
      const first = saveVoiceSettings({ tts_speed: 1.15 });
      await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
      const queued = saveVoiceSettings({ stt_keyterms: ["private-repository"] });
      if (change === "server") server.mockReturnValue("server-b");
      else if (change === "viewer") viewer.mockReturnValue("viewer-b");
      else generation.mockReturnValue(2);
      finish(Response.json(optedIn));
      await Promise.all([first, queued]);
      expect(readVoicePreferences()).toEqual(DEFAULT_VOICE_PREFERENCES);
      expect(fetch).toHaveBeenCalledTimes(2);
      fetch.mockResolvedValueOnce(Response.json(DEFAULT_VOICE_PREFERENCES));
      await fetchVoiceSettings();
      expect(readVoicePreferences().stt_keyterms).toEqual([]);
    },
  );

  it("preserves the latest opt-out across an initial read and overlapping writes", async () => {
    const optedIn = { ...DEFAULT_VOICE_PREFERENCES, cloud_opt_in: true };
    let finishRead!: (res: Response) => void;
    let finishFirstWrite!: (res: Response) => void;
    const request = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishRead = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishFirstWrite = resolve;
          }),
      )
      .mockResolvedValueOnce(Response.json(DEFAULT_VOICE_PREFERENCES));
    const read = fetchVoiceSettings();
    const first = saveVoiceSettings(optedIn);
    await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    const second = saveVoiceSettings(DEFAULT_VOICE_PREFERENCES);
    finishRead(Response.json(optedIn));
    await read;
    expect(readVoicePreferences().cloud_opt_in).toBe(false);
    expect(request).toHaveBeenCalledTimes(2);
    finishFirstWrite(Response.json(optedIn));
    await Promise.all([first, second]);
    expect(request).toHaveBeenCalledTimes(3);
    expect(readVoicePreferences().cloud_opt_in).toBe(false);
  });

  it("keeps cloud actions disabled on a failed save and permits a retry", async () => {
    const optedIn = { ...DEFAULT_VOICE_PREFERENCES, cloud_opt_in: true };
    vi.spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(
        Response.json({ error: { message: "Store unavailable" } }, { status: 503 }),
      )
      .mockResolvedValueOnce(Response.json(optedIn));
    await expect(saveVoiceSettings(optedIn)).rejects.toThrow("Store unavailable");
    expect(readVoicePreferences().cloud_opt_in).toBe(false);
    await saveVoiceSettings(optedIn);
    expect(readVoicePreferences().cloud_opt_in).toBe(true);
  });
});

describe("sanitizeTextForSpeech", () => {
  it.each([
    "Password: `river maple cedar`",
    "Password: ``river `maple` cedar``",
    "> > ~~~python\n> > river maple cedar\n> > ~~~",
    "1. ~~~sql\n   SELECT 'river maple cedar'\n   ~~~",
    "1.\t~~~sql\n\tSELECT 'river maple cedar'\n\t~~~",
    "> - ```sql\n>   SELECT 'river maple cedar'\n>   ```",
    "`docker login --password 'river maple cedar'`",
    "postgresql+driver://river:maple@db.example.org/cedar",
  ])("omits private Markdown and URLs from local and cloud speech", (privateText) => {
    const speech = sanitizeTextForSpeech(privateText + "\nPublic summary");
    for (const output of [speech.text, speech.requestText]) {
      expect(output).not.toMatch(/river|maple|cedar|db\.example/);
      expect(output).toContain("Public summary");
    }
  });
  it("omits code blocks, tables, URLs and redacts secrets", () => {
    const pemFence = (verb: "BEGIN" | "END") => `-----${verb} PRIVATE KEY-----`;
    const input = [
      "### Build passed",
      "Key sk-proj-secretvalue1234567890",
      "Authorization: Basic dTpw",
      "**Password:** example-private-value",
      "__API key__: private-phrase",
      "~~~~example\r\n```\r\nsensitive-code\r\n~~~\r\nprivate-source\r\n~~~~~",
      "Access token dapi1234567890abc",
      "",
      "    command contains sensitive-code",
      "",
      "| Name |",
      "| --- |",
      "| private-column |",
      `${pemFence("BEGIN")}\nprivate-material\n${pemFence("END")}`,
      'password="hidden phrase" and sk_samplecredential123456',
      "```ts\nconsole.log('secret');\n```",
      "| A | B |",
      "| --- | --- |",
      "| 1 | 2 |",
      "Read [the guide](https://example.com/guide) and https://example.com/raw",
    ].join("\n");

    const { text: spoken } = sanitizeTextForSpeech(input);
    expect(spoken).not.toMatch(
      /private-material|hidden phrase|sk_samplecredential|dTpw|dapi123|sensitive-code|private-column|example-private-value|private-phrase|private-source/,
    );
    expect(spoken).not.toContain("sk-proj-secretvalue1234567890");
    expect(spoken).toContain("redacted secret");
    expect(spoken).toContain("Code block omitted.");
    expect(spoken).not.toContain("console.log");
    expect(spoken).toContain("Table omitted.");
    expect(spoken).not.toContain("https://example.com");
    expect(spoken).toContain("the guide");
  });
});

describe("speech limits", () => {
  it("counts Unicode code points and reserves space for a spoken truncation notice", () => {
    const boundary = "🚀".repeat(4096);
    expect(sanitizeTextForSpeech(boundary)).toEqual({
      text: boundary,
      requestText: boundary,
      truncated: false,
    });
    const { text, requestText, truncated } = sanitizeTextForSpeech(boundary + "more");
    expect(truncated).toBe(true);
    expect(Array.from(text)).toHaveLength(4096);
    expect(text.endsWith("reply truncated for read-aloud")).toBe(true);
    expect(requestText).toBe(boundary + "m");
  });
});

describe("buildDictationUrl", () => {
  it("sends the profile and selected provider options without vocabulary", () => {
    const url = buildDictationUrl({
      provider: "openai",
      model: "gpt-live-transcribe",
      language: "en-GB",
      profile: "manual",
    });
    expect(url).toContain("/v1/dictation/stream");
    expect(url).toContain("provider=openai");
    expect(url).toContain("model=gpt-live-transcribe");
    expect(url).toContain("language=en-GB");
    expect(url).toContain("profile=manual");
    expect(new URL(url).searchParams.has("keyterms")).toBe(false);
  });
});

describe("conversation_instructions normalization and resolution", () => {
  it("trims, strips control chars, and caps conversation_instructions at 500 chars", () => {
    const normalized = normalizeVoicePreferences({
      conversation_instructions: `  Be terse.\u0000 ${"x".repeat(600)}`,
    });
    expect(normalized.conversation_instructions).not.toBeNull();
    expect(normalized.conversation_instructions).not.toContain("\u0000");
    expect(normalized.conversation_instructions?.length).toBe(500);
    expect(normalized.conversation_instructions?.startsWith("Be terse. ")).toBe(true);

    expect(
      normalizeVoicePreferences({ conversation_instructions: "   " }).conversation_instructions,
    ).toBeNull();
  });

  it("includes instructions for custom live mode and omits them for named profiles or cascaded mode", () => {
    const caps: VoiceCapabilities = {
      enabled: true,
      allow_cloud: true,
      custom_cloud_allowed: true,
      default_profile: "local",
      default_dictation_engine: "sherpa",
      transcription_providers: [],
      synthesis_providers: [],
      conversation_providers: [
        {
          id: "openai-live",
          label: "OpenAI Realtime",
          roles: ["conversation"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI",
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
      profiles: [
        {
          id: "team",
          label: "Team",
          transcription: null,
          synthesis: null,
          conversation: { provider: "openai-live", model: "gpt-realtime", voice: "coral" },
        },
      ],
    };
    const customLive = resolveEffectiveConversation(
      {
        ...DEFAULT_VOICE_PREFERENCES,
        cloud_opt_in: true,
        conversation_mode: "live",
        conversation_profile: "custom",
        conversation_instructions: "Keep replies short.",
      },
      caps,
    );
    expect(customLive.instructions).toBe("Keep replies short.");

    const namedProfileLive = resolveEffectiveConversation(
      {
        ...DEFAULT_VOICE_PREFERENCES,
        cloud_opt_in: true,
        conversation_mode: "live",
        conversation_profile: "team",
        conversation_instructions: "Keep replies short.",
      },
      caps,
    );
    expect(namedProfileLive.instructions).toBeNull();

    const cascaded = resolveEffectiveConversation(
      {
        ...DEFAULT_VOICE_PREFERENCES,
        conversation_mode: "cascaded",
        conversation_instructions: "Keep replies short.",
      },
      caps,
    );
    expect(cascaded.instructions).toBeNull();
  });

  it("preserves custom model and voice IDs when unpinned and honors advertised speed bounds", () => {
    const caps: VoiceCapabilities = {
      enabled: true,
      allow_cloud: true,
      custom_cloud_allowed: true,
      default_profile: "local",
      default_dictation_engine: "sherpa",
      profiles: [],
      transcription_providers: [
        {
          id: "openai",
          label: "OpenAI",
          roles: ["transcription"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI API",
          streaming: true,
          models: ["gpt-4o-transcribe"],
          default_model: "gpt-4o-transcribe",
          allows_custom_models: true,
          voices: [],
          default_voice: null,
          allows_custom_voices: false,
          supports_language: true,
          supports_keyterms: true,
          supports_speed: false,
        },
      ],
      synthesis_providers: [
        {
          id: "openai",
          label: "OpenAI",
          roles: ["synthesis"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI API",
          streaming: true,
          models: ["gpt-realtime-2.1-mini"],
          default_model: "gpt-realtime-2.1-mini",
          allows_custom_models: true,
          voices: [{ id: "coral", label: "Coral" }],
          default_voice: "coral",
          allows_custom_voices: true,
          supports_language: false,
          supports_keyterms: false,
          supports_speed: true,
          min_speed: 0.6,
          max_speed: 1.8,
        },
      ],
      conversation_providers: [
        {
          id: "openai-live",
          label: "OpenAI Realtime",
          roles: ["conversation"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI",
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

    const stt = resolveEffectiveStt(
      {
        ...DEFAULT_VOICE_PREFERENCES,
        cloud_opt_in: true,
        stt_profile: "custom",
        stt_provider: "openai",
        stt_model: "gpt-transcribe-2099",
      },
      caps,
    );
    expect(stt.model).toBe("gpt-transcribe-2099");

    const tts = resolveEffectiveTts(
      {
        ...DEFAULT_VOICE_PREFERENCES,
        cloud_opt_in: true,
        tts_profile: "custom",
        tts_provider: "openai",
        tts_model: "gpt-tts-2099",
        tts_voice: "juniper",
        tts_speed: 1.75,
      },
      caps,
    );
    expect(tts.model).toBe("gpt-tts-2099");
    expect(tts.voice).toBe("juniper");
    expect(tts.speed).toBe(1.75);

    const live = resolveEffectiveConversation(
      {
        ...DEFAULT_VOICE_PREFERENCES,
        cloud_opt_in: true,
        conversation_mode: "live",
        conversation_profile: "custom",
        conversation_model: "gpt-realtime-2099",
        conversation_voice: "juniper",
      },
      caps,
    );
    expect(live.model).toBe("gpt-realtime-2099");
    expect(live.voice).toBe("juniper");
  });

  it("accepts open provider IDs from newer servers and derives cloud status from descriptor.external_data", () => {
    const parsed = parseServerPreferences({
      ...DEFAULT_VOICE_PREFERENCES,
      stt_profile: "custom",
      tts_profile: "custom",
      stt_provider: "deepgram",
      tts_provider: "cartesia",
      cloud_opt_in: true,
    });
    expect(parsed.stt_provider).toBe("deepgram");
    expect(parsed.tts_provider).toBe("cartesia");

    expect(() =>
      parseServerPreferences({ ...DEFAULT_VOICE_PREFERENCES, stt_provider: "" }),
    ).toThrow("invalid voice settings");
    expect(() =>
      parseServerPreferences({ ...DEFAULT_VOICE_PREFERENCES, tts_provider: "../evil" }),
    ).toThrow("invalid voice settings");

    expect(isCloudVoiceProvider("deepgram", { external_data: true })).toBe(true);
    expect(isCloudVoiceProvider("local-whisper", { external_data: false })).toBe(false);
    expect(isCloudVoiceProvider("browser", { external_data: true })).toBe(false);
    expect(isCloudVoiceProvider("openai")).toBe(true);
    expect(isCloudVoiceProvider("sherpa")).toBe(false);
  });

  it("pins provider alongside named profiles in buildDictationStartOptions", () => {
    expect(
      buildDictationStartOptions(
        { stt_profile: "corporate" },
        { provider: "openai", model: "gpt-live-transcribe", language: "en" },
      ),
    ).toEqual({
      profile: "corporate",
      provider: "openai",
      model: "gpt-live-transcribe",
      language: "en",
    });
    expect(
      buildDictationStartOptions(
        { stt_profile: "auto-named" },
        { provider: "auto", model: null, language: null },
      ),
    ).toEqual({ profile: "auto-named", provider: "auto" });
    expect(
      buildDictationStartOptions(
        { stt_profile: "local" },
        { provider: "auto", model: null, language: null },
      ),
    ).toBeUndefined();
  });
});

describe("voicePreferences F4 save resilience and F5 older-server / retry semantics", () => {
  it("preserves cloud_opt_in when a non-opt-in save fails", async () => {
    const optedIn = { ...DEFAULT_VOICE_PREFERENCES, cloud_opt_in: true, tts_speed: 1.0 };
    vi.spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(Response.json(optedIn))
      .mockResolvedValueOnce(
        Response.json({ error: { message: "Transient error" } }, { status: 503 }),
      );
    await fetchVoiceSettings();
    expect(readVoicePreferences().cloud_opt_in).toBe(true);

    await expect(saveVoiceSettings({ tts_speed: 1.25 })).rejects.toThrow("Transient error");
    expect(readVoicePreferences().cloud_opt_in).toBe(true);
    expect(readVoicePreferences().tts_speed).toBe(1.0);
  });

  it("fails closed only while an explicit cloud_opt_in=false save is in flight", async () => {
    const optedIn = { ...DEFAULT_VOICE_PREFERENCES, cloud_opt_in: true };
    let finishOptOut!: (res: Response) => void;
    vi.spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(Response.json(optedIn))
      .mockResolvedValueOnce(Response.json(SAMPLE_CAPS))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishOptOut = resolve;
          }),
      );
    await Promise.all([fetchVoiceSettings(), fetchVoiceCapabilities()]);
    expect(confirmedVoiceSettings()?.preferences.cloud_opt_in).toBe(true);

    const optOutPromise = saveVoiceSettings({ cloud_opt_in: false });
    expect(readVoicePreferences().cloud_opt_in).toBe(false);
    expect(confirmedVoiceSettings()?.preferences.cloud_opt_in).toBe(false);

    await vi.waitFor(() => expect(finishOptOut).toBeTypeOf("function"));
    finishOptOut(Response.json({ ...optedIn, cloud_opt_in: false }));
    await optOutPromise;
    expect(readVoicePreferences().cloud_opt_in).toBe(false);
  });

  it("applies every succeeded FIFO save even if a later queued save fails", async () => {
    const initial = { ...DEFAULT_VOICE_PREFERENCES, cloud_opt_in: true, tts_speed: 1.0 };
    const afterFirst = { ...initial, tts_speed: 1.25 };
    let finishFirst!: (res: Response) => void;
    vi.spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(Response.json(initial))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishFirst = resolve;
          }),
      )
      .mockResolvedValueOnce(
        Response.json({ error: { message: "Second save failed" } }, { status: 503 }),
      );

    await fetchVoiceSettings();
    const first = saveVoiceSettings({ tts_speed: 1.25 });
    const second = saveVoiceSettings({ stt_keyterms: ["Omnigent"] });

    await vi.waitFor(() => expect(finishFirst).toBeTypeOf("function"));
    finishFirst(Response.json(afterFirst));
    await first;
    await expect(second).rejects.toThrow("Second save failed");

    expect(readVoicePreferences().tts_speed).toBe(1.25);
    expect(readVoicePreferences().cloud_opt_in).toBe(true);
    expect(readVoicePreferences().stt_keyterms).toEqual([]);
  });

  it("reports unsupported on older 404 servers and allows local browser defaults", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
      new Response("Not Found", { status: 404 }),
    );
    await Promise.all([fetchVoiceSettings(), fetchVoiceCapabilities()]);
    expect(getVoiceConfigStatus()).toBe("unsupported");
    expect(confirmedVoiceSettings()).toEqual({
      preferences: DEFAULT_VOICE_PREFERENCES,
      capabilities: null,
    });
  });

  it("reports error on transient 5xx failures and recovers cleanly on retry", async () => {
    const spy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(new Response("Unavailable", { status: 503 }))
      .mockResolvedValueOnce(new Response("Unavailable", { status: 503 }));

    await Promise.all([fetchVoiceSettings(), fetchVoiceCapabilities()]);
    expect(getVoiceConfigStatus()).toBe("error");
    expect(confirmedVoiceSettings()).toBeNull();

    spy
      .mockResolvedValueOnce(Response.json(DEFAULT_VOICE_PREFERENCES))
      .mockResolvedValueOnce(Response.json(SAMPLE_CAPS));
    await Promise.all([fetchVoiceSettings(), fetchVoiceCapabilities()]);
    expect(getVoiceConfigStatus()).toBe("ready");
    expect(confirmedVoiceSettings()?.capabilities).toMatchObject({
      enabled: true,
      allow_cloud: true,
      default_profile: "local",
    });
  });

  it("selects live conversation provider dynamically from advertised conversation_providers", () => {
    const caps: VoiceCapabilities = {
      ...SAMPLE_CAPS,
      conversation_providers: [
        {
          id: "cascaded",
          label: "Turn-based",
          roles: ["conversation"],
          available: true,
          unavailable_reason: null,
          external_data: false,
          data_destination: "Local",
          streaming: true,
          models: [],
          default_model: null,
          voices: [],
          default_voice: null,
          supports_language: true,
          supports_keyterms: false,
          supports_speed: true,
        },
        {
          id: "openai-live",
          label: "OpenAI Realtime",
          roles: ["conversation"],
          available: false,
          unavailable_reason: "api_key_missing",
          external_data: true,
          data_destination: "OpenAI Realtime",
          streaming: true,
          models: ["gpt-realtime"],
          default_model: "gpt-realtime",
          voices: [{ id: "coral", label: "Coral" }],
          default_voice: "coral",
          supports_language: false,
          supports_keyterms: false,
          supports_speed: false,
        },
        {
          id: "gemini-live",
          label: "Gemini Live",
          roles: ["conversation"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "Gemini Live API",
          streaming: true,
          models: ["gemini-live-2.5"],
          default_model: "gemini-live-2.5",
          voices: [{ id: "aoede", label: "Aoede" }],
          default_voice: "aoede",
          supports_language: false,
          supports_keyterms: false,
          supports_speed: false,
        },
      ],
    };
    const resolved = resolveEffectiveConversation(
      { ...DEFAULT_VOICE_PREFERENCES, cloud_opt_in: true, conversation_mode: "live" },
      caps,
    );
    expect(resolved.provider).toBe("gemini-live");
    expect(resolved.model).toBe("gemini-live-2.5");
    expect(resolved.voice).toBe("aoede");
    expect(resolved.blockedReason).toBeNull();
  });

  it("defaults conversation_live_dispatch to confirm, normalizes auto, persists patches, and parses live_auto_dispatch_allowed", async () => {
    expect(DEFAULT_VOICE_PREFERENCES.conversation_live_dispatch).toBe("confirm");
    expect(normalizeVoicePreferences({}).conversation_live_dispatch).toBe("confirm");
    expect(
      normalizeVoicePreferences({ conversation_live_dispatch: "auto" }).conversation_live_dispatch,
    ).toBe("auto");
    expect(
      normalizeVoicePreferences({ conversation_live_dispatch: "invalid" })
        .conversation_live_dispatch,
    ).toBe("confirm");

    const parsedLegacy = parseServerPreferences({
      stt_provider: "auto",
      tts_provider: "browser",
      cloud_opt_in: false,
    });
    expect(parsedLegacy.conversation_live_dispatch).toBe("confirm");

    const parsedAuto = parseServerPreferences({
      ...DEFAULT_VOICE_PREFERENCES,
      conversation_live_dispatch: "auto",
    });
    expect(parsedAuto.conversation_live_dispatch).toBe("auto");

    const putSpy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(Response.json(parsedAuto));
    await saveVoiceSettings({ conversation_live_dispatch: "auto" });
    expect(putSpy).toHaveBeenCalledWith(
      "/v1/settings/voice",
      expect.objectContaining({
        method: "PUT",
        body: JSON.stringify({ conversation_live_dispatch: "auto" }),
      }),
    );
    expect(readVoicePreferences().conversation_live_dispatch).toBe("auto");

    const capsAllowed = parseVoiceCapabilities({
      ...SAMPLE_CAPS,
      live_auto_dispatch_allowed: true,
    });
    const capsDisallowed = parseVoiceCapabilities({
      ...SAMPLE_CAPS,
      live_auto_dispatch_allowed: false,
    });
    const capsOmitted = parseVoiceCapabilities({ ...SAMPLE_CAPS });
    expect(resolveLiveAutoDispatchAllowed(capsAllowed)).toBe(true);
    expect(resolveLiveAutoDispatchAllowed(capsDisallowed)).toBe(false);
    expect(resolveLiveAutoDispatchAllowed(capsOmitted)).toBe(false);
    expect(resolveLiveAutoDispatchAllowed(null)).toBe(false);
  });

  it("deduplicates overlapping provider labels and destinations in the dock footer summary", () => {
    expect(
      formatConversationFooterSummary({
        mode: "live",
        label: "OpenAI Realtime (WebRTC + Sideband)",
        dataDestination: "OpenAI Realtime WebRTC + server sideband",
      }),
    ).toBe("OpenAI Realtime WebRTC + server sideband");
    expect(
      formatConversationFooterSummary({
        mode: "live",
        label: "Gemini Live",
        dataDestination: "Gemini Live API",
      }),
    ).toBe("Gemini Live API");
    expect(
      formatConversationFooterSummary({
        mode: "live",
        label: "Custom Live Voice",
        dataDestination: "Local server",
      }),
    ).toBe("Custom Live Voice · Local server");
    expect(
      formatConversationFooterSummary({
        mode: "cascaded",
        label: "Turn-based (Automatic dictation → Agent → Browser Speech Synthesis)",
        dataDestination: "Capture: Browser speech service · Playback: Local browser",
      }),
    ).toBe(
      "Turn-based (Automatic dictation → Agent → Browser Speech Synthesis) · Capture: Browser speech service · Playback: Local browser",
    );
  });
});
