/**
 * Pure voice policy, provider normalization, and effective STT/TTS option
 * resolution. No React hooks, global mutable state, or network I/O live here.
 */

import type {
  VoiceCapabilities,
  VoiceProviderCapability,
  VoiceRoleCapability,
} from "./capabilities";
import type { DictationStartOptions } from "./dictation";

export interface VoicePreferences {
  stt_profile: string;
  tts_profile: string;
  stt_provider: string;
  stt_model: string | null;
  stt_language: string | null;
  stt_keyterms: string[];
  tts_provider: string;
  tts_model: string | null;
  tts_voice: string | null;
  tts_speed: number;
  cloud_opt_in: boolean;
}

export const DEFAULT_VOICE_PREFERENCES: VoicePreferences = {
  stt_profile: "local",
  tts_profile: "local",
  stt_provider: "auto",
  stt_model: null,
  stt_language: null,
  stt_keyterms: [],
  tts_provider: "browser",
  tts_model: null,
  tts_voice: null,
  tts_speed: 1.0,
  cloud_opt_in: false,
};

/** Safe open-set provider ID format (letters, digits, dot, underscore, hyphen). */
const SAFE_PROVIDER_ID_RE = /^[a-z0-9][a-z0-9._-]{0,63}$/;

/** Known cloud provider IDs used only as a fallback before capabilities load. */
const FALLBACK_CLOUD_PROVIDERS = new Set(["openai", "elevenlabs"]);

/** Built-in non-cloud provider IDs that never require server cloud opt-in. */
const NON_CLOUD_PROVIDERS = new Set(["auto", "browser"]);

export function isValidVoiceProviderId(raw: unknown): raw is string {
  if (typeof raw !== "string") return false;
  const normalized = raw.trim().toLowerCase();
  return SAFE_PROVIDER_ID_RE.test(normalized);
}

/**
 * Whether *providerId* is a cloud voice provider gated by ``cloud_opt_in`` and
 * server ``allow_cloud`` policy. Prefers the server-advertised
 * ``descriptor.external_data`` flag, falling back to known cloud IDs only when
 * capabilities have not advertised the provider.
 */
export function isCloudVoiceProvider(
  providerId: string,
  descriptor?: Pick<VoiceProviderCapability, "external_data"> | null,
): boolean {
  const normalized = providerId.trim().toLowerCase();
  if (!normalized || NON_CLOUD_PROVIDERS.has(normalized)) return false;
  if (descriptor != null) return descriptor.external_data === true;
  return FALLBACK_CLOUD_PROVIDERS.has(normalized);
}

export function normalizeVoicePreferences(raw: unknown): VoicePreferences {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
    return { ...DEFAULT_VOICE_PREFERENCES };
  }
  const obj = raw as Record<string, unknown>;
  const profile =
    typeof obj.profile === "string" && obj.profile.trim() ? obj.profile.trim() : "local";
  const sttRaw = typeof obj.stt_provider === "string" ? obj.stt_provider.trim().toLowerCase() : "";
  const stt_provider = SAFE_PROVIDER_ID_RE.test(sttRaw)
    ? sttRaw
    : DEFAULT_VOICE_PREFERENCES.stt_provider;
  const stt_model =
    typeof obj.stt_model === "string" && obj.stt_model.trim() ? obj.stt_model.trim() : null;
  const stt_language =
    typeof obj.stt_language === "string" && obj.stt_language.trim()
      ? obj.stt_language.trim()
      : null;
  const stt_keyterms = Array.isArray(obj.stt_keyterms)
    ? obj.stt_keyterms
        .filter((k): k is string => typeof k === "string")
        .map((k) => k.trim())
        .filter((k) => k.length > 0 && k.length <= 64)
        .slice(0, 50)
    : [];

  const ttsRaw = typeof obj.tts_provider === "string" ? obj.tts_provider.trim().toLowerCase() : "";
  const tts_provider = SAFE_PROVIDER_ID_RE.test(ttsRaw)
    ? ttsRaw
    : DEFAULT_VOICE_PREFERENCES.tts_provider;
  const tts_model =
    typeof obj.tts_model === "string" && obj.tts_model.trim() ? obj.tts_model.trim() : null;
  const tts_voice =
    typeof obj.tts_voice === "string" && obj.tts_voice.trim() ? obj.tts_voice.trim() : null;
  const rawSpeed = typeof obj.tts_speed === "number" ? obj.tts_speed : 1.0;
  const tts_speed = Number.isFinite(rawSpeed)
    ? Math.round(Math.max(0.5, Math.min(2.0, rawSpeed)) * 100) / 100
    : 1.0;
  const cloud_opt_in = obj.cloud_opt_in === true;

  return {
    stt_profile:
      typeof obj.stt_profile === "string" && obj.stt_profile.trim()
        ? obj.stt_profile.trim()
        : profile,
    tts_profile:
      typeof obj.tts_profile === "string" && obj.tts_profile.trim()
        ? obj.tts_profile.trim()
        : profile,
    stt_provider,
    stt_model,
    stt_language,
    stt_keyterms,
    tts_provider,
    tts_model,
    tts_voice,
    tts_speed,
    cloud_opt_in,
  };
}

export function parseServerPreferences(raw: unknown): VoicePreferences {
  if (
    !raw ||
    typeof raw !== "object" ||
    Array.isArray(raw) ||
    !("stt_provider" in raw) ||
    !isValidVoiceProviderId(raw.stt_provider) ||
    !("tts_provider" in raw) ||
    !isValidVoiceProviderId(raw.tts_provider) ||
    !("cloud_opt_in" in raw) ||
    typeof raw.cloud_opt_in !== "boolean"
  ) {
    throw new Error("Server returned invalid voice settings.");
  }
  return normalizeVoicePreferences(raw);
}

export interface EffectiveSttSelection {
  /** ``"auto"`` preserves legacy default dictation path; explicit ids target that provider. */
  provider: string;
  model: string | null;
  language: string | null;
  keyterms: string[];
  isCloud: boolean;
  /** Non-null when an explicit selection cannot run and must fail closed. */
  blockedReason: string | null;
  label: string;
  dataDestination: string;
}

export function findProvider(
  providers: readonly VoiceProviderCapability[] | undefined,
  id: string,
): VoiceProviderCapability | undefined {
  return providers?.find((p) => p.id === id);
}

export function unavailableReasonText(reason: string | null, providerId: string): string {
  switch (reason) {
    case "credential_unavailable":
      return "Ask the server operator to restore access to the voice credential store.";
    case "api_key_missing":
      return providerId === "openai"
        ? "Set OPENAI_API_KEY on the server to enable OpenAI voice."
        : providerId === "elevenlabs"
          ? "Set ELEVENLABS_API_KEY on the server to enable ElevenLabs voice."
          : "Server API key is not configured.";
    case "cloud_disabled":
      return "Cloud voice providers are disabled by server policy (local-only mode).";
    case "voice_disabled":
      return "Voice features are disabled on this server.";
    case "provider_disabled":
      return "This voice provider is disabled on the server.";
    case "extra_not_installed":
      return "Install the omnigent[dictation] extra on the server to use local Sherpa.";
    case "models_missing":
      return "Download local dictation models on the server to use Sherpa.";
    case "remote_url_missing":
      return "Set OMNIGENT_DICTATION_REMOTE_URL on the server to use a remote worker.";
    default:
      return "This voice provider is currently unavailable on the server.";
  }
}

function selectionBlockedReason(
  provider: string,
  profile: string,
  role: "transcription" | "synthesis",
  prefs: VoicePreferences,
  caps: VoiceCapabilities | null | undefined,
  descriptor: VoiceProviderCapability | undefined,
): string | null {
  if (caps && !caps.enabled) return unavailableReasonText("voice_disabled", provider);
  const named =
    profile === "custom" ? undefined : caps?.profiles.find((item) => item.id === profile);
  if (caps && profile !== "custom" && named?.[role]?.provider !== provider) {
    return "Select a server-authorized voice profile in Settings → Voice.";
  }
  if (isCloudVoiceProvider(provider, descriptor)) {
    if (!prefs.cloud_opt_in)
      return "Enable cloud voice opt-in in Settings → Voice before using this provider.";
    if (!caps || !descriptor) return "Server does not advertise this cloud voice provider.";
    if (!caps.allow_cloud) return unavailableReasonText("cloud_disabled", provider);
    if (profile === "custom" && !caps.custom_cloud_allowed)
      return "Select a server-authorized voice profile in Settings → Voice.";
  }
  if (role === "transcription" && provider !== "auto" && provider !== "browser" && !descriptor)
    return "Server does not advertise the selected dictation provider.";
  if (role === "synthesis" && provider !== "browser" && !descriptor)
    return "Server does not advertise the selected read-aloud provider.";
  return descriptor && !descriptor.available
    ? unavailableReasonText(descriptor.unavailable_reason, provider)
    : null;
}

export function sttProfileSettings(id: string, role: VoiceRoleCapability) {
  return {
    stt_profile: id,
    stt_provider: role.provider,
    stt_model: role.model ?? null,
    stt_language: role.language ?? null,
    stt_keyterms: role.keyterms ?? [],
  };
}

export function ttsProfileSettings(id: string, role: VoiceRoleCapability) {
  return {
    tts_profile: id,
    tts_provider: role.provider,
    tts_model: role.model ?? null,
    tts_voice: role.voice ?? null,
    tts_speed: role.speed ?? 1,
  };
}

export function resolveEffectiveStt(
  prefs: VoicePreferences,
  caps: VoiceCapabilities | null | undefined,
): EffectiveSttSelection {
  const role = caps?.profiles.find((profile) => profile.id === prefs.stt_profile)?.transcription;
  const settings =
    role?.provider === prefs.stt_provider ? sttProfileSettings(prefs.stt_profile, role) : prefs;
  const provider = settings.stt_provider;
  const descriptor = findProvider(caps?.transcription_providers, provider);
  const isCloud = isCloudVoiceProvider(provider, descriptor);
  const label = descriptor?.label ?? (provider === "auto" ? "Automatic dictation" : provider);
  const dataDestination =
    provider === "auto"
      ? "Browser speech service or configured server"
      : (descriptor?.data_destination ??
        (provider === "browser"
          ? "Browser speech service"
          : isCloud
            ? label + " API"
            : "Local server"));
  return {
    provider,
    model:
      settings.stt_model &&
      (role ||
        descriptor?.allows_custom_models ||
        !descriptor?.models.length ||
        descriptor.models.includes(settings.stt_model))
        ? settings.stt_model
        : (descriptor?.default_model ?? null),
    language: settings.stt_language,
    keyterms: settings.stt_keyterms,
    isCloud,
    blockedReason: selectionBlockedReason(
      provider,
      prefs.stt_profile,
      "transcription",
      prefs,
      caps,
      descriptor,
    ),
    label,
    dataDestination,
  };
}

/**
 * Build WebSocket start options for ``DictationSession.start`` with consistent
 * destination pinning: whenever a named profile is active, ``provider`` is
 * always sent alongside ``profile`` so the server fails closed if an admin
 * changes that profile's provider mid-session.
 */
export function buildDictationStartOptions(
  prefs: Pick<VoicePreferences, "stt_profile">,
  effectiveStt: Pick<EffectiveSttSelection, "provider" | "model" | "language">,
): DictationStartOptions | undefined {
  const profile = prefs.stt_profile !== "custom" ? prefs.stt_profile : undefined;
  if (effectiveStt.provider !== "auto" && effectiveStt.provider !== "browser") {
    return {
      provider: effectiveStt.provider,
      model: effectiveStt.model,
      language: effectiveStt.language,
      ...(profile ? { profile } : {}),
    };
  }
  if (profile && profile !== "local") {
    return { profile, provider: effectiveStt.provider };
  }
  return undefined;
}

export interface EffectiveTtsSelection {
  provider: string;
  model: string | null;
  voice: string | null;
  speed: number;
  isCloud: boolean;
  blockedReason: string | null;
  label: string;
}

export function effectiveSpeechSpeed(
  provider: string,
  speed: number,
  bounds?: { min?: number; max?: number },
): number {
  const min = bounds?.min ?? (provider === "elevenlabs" ? 0.7 : 0.5);
  const max = bounds?.max ?? (provider === "elevenlabs" ? 1.2 : provider === "openai" ? 1.5 : 2);
  return Math.min(max, Math.max(min, speed));
}

export function resolveEffectiveTts(
  prefs: VoicePreferences,
  caps: VoiceCapabilities | null | undefined,
): EffectiveTtsSelection {
  const role = caps?.profiles.find((profile) => profile.id === prefs.tts_profile)?.synthesis;
  const settings =
    role?.provider === prefs.tts_provider ? ttsProfileSettings(prefs.tts_profile, role) : prefs;
  const provider = settings.tts_provider;
  const descriptor = findProvider(caps?.synthesis_providers, provider);
  const supportedVoice =
    descriptor?.allows_custom_voices ||
    !descriptor?.voices.length ||
    descriptor.voices.some((v) => v.id === settings.tts_voice);
  return {
    provider,
    model:
      settings.tts_model &&
      (role ||
        descriptor?.allows_custom_models ||
        !descriptor?.models.length ||
        descriptor.models.includes(settings.tts_model))
        ? settings.tts_model
        : (descriptor?.default_model ?? null),
    voice:
      settings.tts_voice && (role || supportedVoice)
        ? settings.tts_voice
        : (descriptor?.default_voice ?? null),
    speed: effectiveSpeechSpeed(provider, settings.tts_speed, {
      min: descriptor?.min_speed,
      max: descriptor?.max_speed,
    }),
    isCloud: isCloudVoiceProvider(provider, descriptor),
    blockedReason: selectionBlockedReason(
      provider,
      prefs.tts_profile,
      "synthesis",
      prefs,
      caps,
      descriptor,
    ),
    label: descriptor?.label ?? provider,
  };
}
