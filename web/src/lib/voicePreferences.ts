/**
 * Client-side voice preferences, server sync, provider resolution, and speech-safe
 * text sanitization for Dictation (STT) and Read Aloud (TTS).
 *
 * Non-secret settings only: API keys remain strictly on the server and are never
 * stored in localStorage or serialized to clients. Default posture preserves local
 * / browser dictation and browser read-aloud; cloud speech requires explicit opt-in
 * and never triggers silent fallback from local to cloud or between paid providers.
 */

import { useEffect, useSyncExternalStore } from "react";
import {
  parseVoiceCapabilities,
  type VoiceCapabilities,
  type VoiceProviderCapability,
  type VoiceRoleCapability,
} from "./capabilities";
import { authenticatedFetch, getCurrentUserId, subscribeIdentity } from "./identity";
import { getBasePath } from "./basePath";
import {
  getOmnigentHostGeneration,
  getOmnigentServerIdentity,
  subscribeOmnigentHost,
} from "./host";
import { apiErrorFromResponse } from "./sessionsApi";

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

const VALID_STT_PROVIDERS = new Set([
  "auto",
  "browser",
  "sherpa",
  "remote",
  "openai",
  "elevenlabs",
  "fake",
]);
const VALID_TTS_PROVIDERS = new Set(["browser", "openai", "elevenlabs"]);
const CLOUD_PROVIDERS = new Set(["openai", "elevenlabs"]);

export function isCloudVoiceProvider(providerId: string): boolean {
  return CLOUD_PROVIDERS.has(providerId.toLowerCase());
}

export function normalizeVoicePreferences(raw: unknown): VoicePreferences {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
    return { ...DEFAULT_VOICE_PREFERENCES };
  }
  const obj = raw as Record<string, unknown>;
  const profile =
    typeof obj.profile === "string" && obj.profile.trim() ? obj.profile.trim() : "local";
  const sttRaw = typeof obj.stt_provider === "string" ? obj.stt_provider.trim().toLowerCase() : "";
  const stt_provider = VALID_STT_PROVIDERS.has(sttRaw)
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
  const tts_provider = VALID_TTS_PROVIDERS.has(ttsRaw)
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

export function voiceScopeKey(): string {
  return JSON.stringify([
    getOmnigentServerIdentity(),
    getOmnigentHostGeneration(),
    getBasePath(),
    getCurrentUserId(),
  ]);
}

function newVoiceState(scope: string) {
  return {
    scope,
    preferences: undefined as VoicePreferences | null | undefined,
    draft: null as VoicePreferences | null,
    capabilities: undefined as VoiceCapabilities | null | undefined,
    revision: 0,
    capabilityRevision: 0,
    loadingStarted: false,
    saves: Promise.resolve(),
  };
}

let state: ReturnType<typeof newVoiceState> | null = null;
const listeners = new Set<() => void>();
let unsubscribeScope: (() => void) | undefined;

function notifyListeners(): void {
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  if (!listeners.size) {
    const offIdentity = subscribeIdentity(notifyListeners);
    const offHost = subscribeOmnigentHost(notifyListeners);
    unsubscribeScope = () => {
      offIdentity();
      offHost();
    };
  }
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (!listeners.size) unsubscribeScope?.();
  };
}

export function useVoiceScope(): string {
  return useSyncExternalStore(subscribe, voiceScopeKey, voiceScopeKey);
}

function currentState(expectedScope = voiceScopeKey()): ReturnType<typeof newVoiceState> {
  if (expectedScope !== voiceScopeKey()) throw new Error("The active voice account changed.");
  if (!state || state.scope !== expectedScope) state = newVoiceState(expectedScope);
  return state;
}

function isCurrent(owner: ReturnType<typeof newVoiceState>): boolean {
  return owner === state && owner.scope === voiceScopeKey();
}

export function useLiveVoiceCapabilities(): VoiceCapabilities | null {
  return useSyncExternalStore(
    subscribe,
    () => (state && isCurrent(state) ? (state.capabilities ?? null) : null),
    () => null,
  );
}

export function readVoicePreferences(): VoicePreferences {
  return (state && isCurrent(state) && state.preferences) || DEFAULT_VOICE_PREFERENCES;
}

export function confirmedVoiceSettings() {
  if (!state || !isCurrent(state) || !state.preferences || !state.capabilities) return null;
  return { preferences: state.preferences, capabilities: state.capabilities };
}

export function useVoiceInputReady(): boolean {
  return useSyncExternalStore(
    subscribe,
    () =>
      confirmedVoiceSettings() !== null ||
      Boolean(
        state && isCurrent(state) && state.preferences === null && state.capabilities === null,
      ),
    () => false,
  );
}

function parseServerPreferences(raw: unknown): VoicePreferences {
  if (
    !raw ||
    typeof raw !== "object" ||
    !("stt_provider" in raw) ||
    typeof raw.stt_provider !== "string" ||
    !VALID_STT_PROVIDERS.has(raw.stt_provider) ||
    !("tts_provider" in raw) ||
    typeof raw.tts_provider !== "string" ||
    !VALID_TTS_PROVIDERS.has(raw.tts_provider) ||
    !("cloud_opt_in" in raw) ||
    typeof raw.cloud_opt_in !== "boolean"
  ) {
    throw new Error("Server returned invalid voice settings.");
  }
  return normalizeVoicePreferences(raw);
}

export function resetVoicePreferencesCache(): void {
  state = null;
  notifyListeners();
}

export function useVoicePreferences(includeDraft = false): VoicePreferences {
  const scope = useVoiceScope();
  useEffect(() => {
    if (scope !== voiceScopeKey()) return;
    const owner = currentState(scope);
    if (
      !owner.loadingStarted &&
      (owner.preferences === undefined || owner.capabilities === undefined)
    ) {
      owner.loadingStarted = true;
      void Promise.all([
        owner.preferences === undefined && fetchVoiceSettings(),
        owner.capabilities === undefined && fetchVoiceCapabilities(),
      ]).finally(() => {
        owner.loadingStarted = false;
      });
    }
  }, [scope]);
  return useSyncExternalStore(
    subscribe,
    () =>
      includeDraft && state && isCurrent(state) && state.draft
        ? state.draft
        : readVoicePreferences(),
    () => DEFAULT_VOICE_PREFERENCES,
  );
}

export async function fetchVoiceSettings(): Promise<VoicePreferences | null> {
  const owner = currentState();
  if (owner.draft) return null;
  const version = ++owner.revision;
  try {
    const res = await authenticatedFetch("/v1/settings/voice");
    if (!res.ok) {
      if (res.status === 404 && isCurrent(owner) && version === owner.revision) {
        owner.preferences = null;
        notifyListeners();
      }
      return null;
    }
    const saved = parseServerPreferences(await res.json());
    if (!isCurrent(owner) || version !== owner.revision) return null;
    owner.preferences = saved;
    notifyListeners();
    return saved;
  } catch {
    return null;
  }
}

export function saveVoiceSettings(
  patch: Partial<VoicePreferences>,
  scope = voiceScopeKey(),
): Promise<void> {
  const owner = currentState(scope);
  const version = ++owner.revision;
  owner.draft = normalizeVoicePreferences({ ...(owner.draft ?? owner.preferences), ...patch });
  if (owner.preferences) owner.preferences = { ...owner.preferences, cloud_opt_in: false };
  notifyListeners();
  const result = owner.saves
    .then(async () => {
      if (!isCurrent(owner)) return;
      const res = await authenticatedFetch("/v1/settings/voice", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      if (!res.ok) throw await apiErrorFromResponse(res);
      const saved = parseServerPreferences(await res.json());
      if (isCurrent(owner) && version === owner.revision) owner.preferences = saved;
    })
    .finally(() => {
      if (isCurrent(owner) && version === owner.revision) {
        owner.draft = null;
        notifyListeners();
      }
    });
  owner.saves = result.catch(() => {});
  return result;
}

export async function fetchVoiceCapabilities(): Promise<VoiceCapabilities | null> {
  const owner = currentState();
  const version = ++owner.capabilityRevision;
  try {
    const res = await authenticatedFetch("/v1/voice/capabilities");
    if (!res.ok) {
      if (res.status === 404 && isCurrent(owner) && version === owner.capabilityRevision) {
        owner.capabilities = null;
        notifyListeners();
      }
      return null;
    }
    const caps = parseVoiceCapabilities(await res.json());
    if (!isCurrent(owner) || version !== owner.capabilityRevision) return null;
    owner.capabilities = caps ?? undefined;
    notifyListeners();
    return caps;
  } catch {
    return null;
  }
}

/**
 * Save a cloud voice provider API key write-only in the server's secret store
 * (OS keychain / 0600 file). The key is never persisted client-side or echoed back.
 */
export async function saveVoiceProviderCredential(
  providerId: string,
  apiKey: string,
  scope = voiceScopeKey(),
): Promise<VoiceCapabilities> {
  const owner = currentState(scope);
  const res = await authenticatedFetch(
    `/v1/voice/providers/${encodeURIComponent(providerId)}/credential`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_key: apiKey.trim() }),
    },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  const caps = parseVoiceCapabilities(await res.json());
  if (!caps) throw new Error("Server returned invalid voice capabilities.");
  if (!isCurrent(owner)) throw new Error("The active voice account changed.");
  owner.capabilityRevision++;
  owner.capabilities = caps;
  notifyListeners();
  return caps;
}

/** Remove a saved cloud voice provider API key from the server's secret store. */
export async function removeVoiceProviderCredential(
  providerId: string,
  scope = voiceScopeKey(),
): Promise<VoiceCapabilities> {
  const owner = currentState(scope);
  const res = await authenticatedFetch(
    `/v1/voice/providers/${encodeURIComponent(providerId)}/credential`,
    { method: "DELETE" },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  const caps = parseVoiceCapabilities(await res.json());
  if (!caps) throw new Error("Server returned invalid voice capabilities.");
  if (!isCurrent(owner)) throw new Error("The active voice account changed.");
  owner.capabilityRevision++;
  owner.capabilities = caps;
  notifyListeners();
  return caps;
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
  if (isCloudVoiceProvider(provider)) {
    if (!prefs.cloud_opt_in)
      return "Enable cloud voice opt-in in Settings → Voice before using this provider.";
    if (!caps || !descriptor) return "Server does not advertise this cloud voice provider.";
    if (!caps.allow_cloud) return unavailableReasonText("cloud_disabled", provider);
    if (profile === "custom" && !caps.custom_cloud_allowed)
      return "Select a server-authorized voice profile in Settings → Voice.";
  }
  if (role === "transcription" && provider !== "auto" && provider !== "browser" && !descriptor)
    return "Server does not advertise the selected dictation provider.";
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
  const isCloud = isCloudVoiceProvider(provider);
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
    isCloud: isCloudVoiceProvider(provider),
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

const QUOTE_PREFIX_RE = /^(?: {0,3}>[ \t]?)+/;
const LIST_PREFIX_RE = /^[ \t]*(?:(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)+/;
const CLI_SECRET_RE =
  /(?<![\w-])--[\w-]*(?:password|passwd|token|secret|api[_-]?key|credential)[ \t]+(?:(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)|(?:'[^'\n]*'|"(?:\\.|[^"\\\n])*"|\\[^\n]|[^\s'"`\\])+)/gi;
const FENCE_RE = /^[ \t]*(`{3,}|~{3,})(.*)$/;
const FORMATTED_LABEL_RE = /(\*\*|__)([\w .-]+)([:=]?)\1/g;
const PEM_KEY_BLOCK_RE =
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----/gi;
const SECRET_TOKEN_RE =
  /\bsk_[A-Za-z0-9_-]{8,}\b|\bsk-[A-Za-z0-9_-]{10,}\b|\bdapi[A-Za-z0-9]{10,}\b|\bAIza[A-Za-z0-9_-]{20,}\b|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b|\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}\b|\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b|\bBearer\s+\S+/gi;
const OPAQUE_SECRET_RE =
  /(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]{32,}(?![A-Za-z0-9_]))(?=[A-Za-z0-9_]*[a-z])(?=[A-Za-z0-9_]*[A-Z])(?=[A-Za-z0-9_]*[0-9])[A-Za-z0-9_]{32,}(?![A-Za-z0-9_])/g;
const AUTHORIZATION_RE = /\bauthorization\b["']?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n]+)/gi;
const NAMED_SECRET_RE =
  /(?<![\w.-])[\w.-]*(?:token|api(?:[_-]|[ \t]+)?key|secret|password|credential)\b["']?\s*[:=]\s*(?:(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)|"[^"\r\n]*"|'[^'\r\n]*'|(?:(?:basic|bearer)\s+)?\S+)/gi;
const MARKDOWN_LINK_RE = /\[([^\]]+)\]\(([a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^)\s]+)\)/g;
const BARE_URL_RE = /\b[a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^\s<>"']+/g;
const INLINE_CODE_RE = /`([^`\n]+)`/g;
const HEADING_RE = /(^|\n)[ \t]*#{1,6}[ \t]+/g;
const BLOCKQUOTE_RE = /(^|\n)[ \t]*>[ \t]?/g;
const BULLET_RE = /(^|\n)[ \t]*[-*+][ \t]+/g;
const TABLE_SEP_RE = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/;
const EMPHASIS_RE = /(\*\*|__|\*|~~)/g;

function markdownColumns(prefix: string): number {
  let column = 0;
  for (const character of prefix) column += character === "\t" ? 4 - (column % 4) : 1;
  return column;
}

function omitMarkdownBlocks(text: string): string {
  const lines = text.split(/\r\n?|\n/);
  const out: string[] = [];
  let i = 0;
  let fence = "";
  let fenceDepth = 0;
  let listIndent = 0;
  while (i < lines.length) {
    const line = lines[i];
    const prefix = line.match(QUOTE_PREFIX_RE)?.[0] ?? "";
    const depth = prefix.split(">").length - 1;
    const content = line.slice(prefix.length);
    if (
      depth < fenceDepth ||
      (fence &&
        depth === fenceDepth &&
        listIndent &&
        content.trim() &&
        markdownColumns(content.match(/^[ \t]+/)?.[0] ?? "") < listIndent)
    )
      fence = "";
    const listPrefix = !fence ? (content.match(LIST_PREFIX_RE)?.[0] ?? "") : "";
    const marker = content.slice(listPrefix.length).match(FENCE_RE);
    if (fence) {
      if (depth === fenceDepth && marker && marker[1].startsWith(fence) && !marker[2].trim())
        fence = "";
      i++;
      continue;
    }
    if (marker) {
      fence = marker[1];
      fenceDepth = depth;
      listIndent = markdownColumns(listPrefix);
      out.push("Code block omitted.");
      i++;
      continue;
    }
    if (/^(?: {4}|\t)/.test(lines[i]) && (i === 0 || !lines[i - 1].trim())) {
      do {
        i++;
      } while (i < lines.length && (/^(?: {4}|\t)/.test(lines[i]) || !lines[i].trim()));
      out.push("Code block omitted.");
      continue;
    }
    if (
      i + 1 < lines.length &&
      lines[i].includes("|") &&
      lines[i + 1].includes("|") &&
      TABLE_SEP_RE.test(lines[i + 1])
    ) {
      i += 2;
      while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
        i += 1;
      }
      out.push("Table omitted.");
      continue;
    }
    out.push(lines[i]);
    i += 1;
  }
  return out.join("\n");
}

const MAX_SPEECH_CHARS = 4096;
const TRUNCATION_NOTICE = "... reply truncated for read-aloud";

export function sanitizeTextForSpeech(text: string): {
  text: string;
  requestText: string;
  truncated: boolean;
} {
  let cleaned = omitMarkdownBlocks(text.replace(PEM_KEY_BLOCK_RE, "Redacted private key."))
    .replace(FORMATTED_LABEL_RE, "$2$3")
    .replace(AUTHORIZATION_RE, "redacted secret")
    .replace(CLI_SECRET_RE, "redacted secret")
    .replace(NAMED_SECRET_RE, "redacted secret")
    .replace(MARKDOWN_LINK_RE, "$1")
    .replace(BARE_URL_RE, "link")
    .replace(SECRET_TOKEN_RE, "redacted secret")
    .replace(OPAQUE_SECRET_RE, "redacted secret");
  cleaned = cleaned.replace(INLINE_CODE_RE, (_m, inner: string) =>
    inner.length <= 48 && !inner.includes("/") ? inner : "code snippet",
  );
  cleaned = cleaned
    .replace(HEADING_RE, "$1")
    .replace(BLOCKQUOTE_RE, "$1")
    .replace(BULLET_RE, "$1")
    .replace(EMPHASIS_RE, "");
  cleaned = cleaned
    .replace(/[ \t]{2,}/g, " ")
    .replace(/\n{3,}/g, "\n\n")
    .trim();

  const prefix = Array.from(cleaned.slice(0, (MAX_SPEECH_CHARS + 1) * 2)).slice(
    0,
    MAX_SPEECH_CHARS + 1,
  );
  const truncated = prefix.length > MAX_SPEECH_CHARS;
  if (!truncated) return { text: cleaned, requestText: cleaned, truncated };
  const cut = prefix.slice(0, MAX_SPEECH_CHARS - TRUNCATION_NOTICE.length - 1).join("");
  const lastSpace = cut.lastIndexOf(" ");
  const spoken = lastSpace > 0 ? cut.slice(0, lastSpace) : cut;
  return {
    text: spoken.trimEnd() + " " + TRUNCATION_NOTICE,
    requestText: prefix.join(""),
    truncated,
  };
}
