/**
 * Client-side voice preferences store, host-scoped server sync, and React hooks
 * for Dictation (STT), Read Aloud (TTS), and Voice Conversation.
 *
 * Non-secret settings only: API keys remain strictly on the server and are never
 * stored in localStorage or serialized to clients. Default posture preserves local
 * / browser dictation and browser read-aloud; cloud speech requires explicit opt-in
 * and never triggers silent fallback from local to cloud or between paid providers.
 */

import { useEffect, useSyncExternalStore } from "react";
import { parseVoiceCapabilities, type VoiceCapabilities } from "./capabilities";
import { authenticatedFetch, getCurrentUserId, subscribeIdentity } from "./identity";
import { getBasePath } from "./basePath";
import {
  getOmnigentHostGeneration,
  getOmnigentServerIdentity,
  subscribeOmnigentHost,
} from "./host";
import { apiErrorFromResponse } from "./sessionsApi";
import {
  DEFAULT_VOICE_PREFERENCES,
  normalizeVoicePreferences,
  parseServerPreferences,
  type VoicePreferences,
  type VoicePreferencesPatch,
} from "./voicePolicy";

export { omitMarkdownBlocks, sanitizeTextForSpeech, type SanitizedSpeech } from "./speechSanitizer";
export {
  DEFAULT_VOICE_PREFERENCES,
  MAX_CONVERSATION_INSTRUCTIONS_CHARS,
  buildDictationStartOptions,
  effectiveSpeechSpeed,
  findProvider,
  formatConversationFooterSummary,
  isCloudVoiceProvider,
  isValidVoiceProviderId,
  normalizeConversationInstructions,
  normalizeVoicePreferences,
  parseServerPreferences,
  resolveEffectiveConversation,
  resolveEffectiveStt,
  resolveEffectiveTts,
  resolveLiveAutoDispatchAllowed,
  selectLiveConversationProvider,
  sttProfileSettings,
  ttsProfileSettings,
  unavailableReasonText,
  type EffectiveConversationSelection,
  type EffectiveSttSelection,
  type EffectiveTtsSelection,
  type LiveConversationProviderMatch,
  type VoiceConversationMode,
  type VoiceConversationTurnMode,
  type VoiceLiveDispatchMode,
  type VoicePreferences,
  type VoicePreferencesPatch,
} from "./voicePolicy";

export type VoiceConfigStatus = "loading" | "ready" | "unsupported" | "error";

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
    preferencesError: null as string | null,
    capabilitiesError: null as string | null,
    effectivePreferences: DEFAULT_VOICE_PREFERENCES as VoicePreferences,
    effectiveConfirmedPreferences: null as VoicePreferences | null,
    revision: 0,
    capabilityRevision: 0,
    loadingStarted: false,
    saves: Promise.resolve(),
  };
}

type VoiceStoreState = ReturnType<typeof newVoiceState>;

let state: VoiceStoreState | null = null;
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

function syncEffectivePreferences(owner: VoiceStoreState): void {
  if (!owner.preferences) {
    owner.effectivePreferences = DEFAULT_VOICE_PREFERENCES;
    owner.effectiveConfirmedPreferences = null;
    return;
  }
  if (owner.draft?.cloud_opt_in === false && owner.preferences.cloud_opt_in) {
    // Fail closed while an explicit opt-out save is in flight without mutating
    // owner.preferences in place.
    const next = { ...owner.preferences, cloud_opt_in: false };
    owner.effectivePreferences = next;
    owner.effectiveConfirmedPreferences = next;
    return;
  }
  owner.effectivePreferences = owner.preferences;
  owner.effectiveConfirmedPreferences = owner.preferences;
}

export function useVoiceScope(): string {
  return useSyncExternalStore(subscribe, voiceScopeKey, voiceScopeKey);
}

function currentState(expectedScope = voiceScopeKey()): VoiceStoreState {
  if (expectedScope !== voiceScopeKey()) throw new Error("The active voice account changed.");
  if (!state || state.scope !== expectedScope) state = newVoiceState(expectedScope);
  return state;
}

function isCurrent(owner: VoiceStoreState): boolean {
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
  return state && isCurrent(state) ? state.effectivePreferences : DEFAULT_VOICE_PREFERENCES;
}

export function hasPendingVoiceSave(): boolean {
  return Boolean(state && isCurrent(state) && state.draft !== null);
}

export function getVoiceConfigStatus(): VoiceConfigStatus {
  if (!state || !isCurrent(state)) return "loading";
  if (state.preferences === null && state.capabilities === null) return "unsupported";
  if (state.preferences && state.capabilities) return "ready";
  if (state.loadingStarted) return "loading";
  if (state.preferencesError !== null || state.capabilitiesError !== null) return "error";
  if (state.preferences === null || state.capabilities === null) return "unsupported";
  return "loading";
}

export function useVoiceConfigStatus(): VoiceConfigStatus {
  return useSyncExternalStore(subscribe, getVoiceConfigStatus, () => "loading");
}

export function confirmedVoiceSettings(): {
  preferences: VoicePreferences;
  capabilities: VoiceCapabilities | null;
} | null {
  if (!state || !isCurrent(state)) return null;
  if (state.preferences === null && state.capabilities === null) {
    return { preferences: DEFAULT_VOICE_PREFERENCES, capabilities: null };
  }
  if (!state.effectiveConfirmedPreferences || !state.capabilities) return null;
  return {
    preferences: state.effectiveConfirmedPreferences,
    capabilities: state.capabilities,
  };
}

export function useVoiceInputReady(): boolean {
  return useSyncExternalStore(
    subscribe,
    () => confirmedVoiceSettings() !== null,
    () => false,
  );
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
        if (isCurrent(owner)) notifyListeners();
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
      if (isCurrent(owner) && version === owner.revision) {
        if (res.status === 404) {
          owner.preferences = null;
          owner.preferencesError = null;
        } else {
          owner.preferencesError = `Failed to load voice settings (HTTP ${res.status}).`;
        }
        syncEffectivePreferences(owner);
        notifyListeners();
      }
      return null;
    }
    const saved = parseServerPreferences(await res.json());
    if (!isCurrent(owner) || version !== owner.revision) return null;
    owner.preferences = saved;
    owner.preferencesError = null;
    syncEffectivePreferences(owner);
    notifyListeners();
    return saved;
  } catch (err) {
    if (isCurrent(owner) && version === owner.revision) {
      owner.preferencesError =
        err instanceof Error ? err.message : "Could not load voice settings.";
      notifyListeners();
    }
    return null;
  }
}

export function saveVoiceSettings(
  patch: VoicePreferencesPatch,
  scope = voiceScopeKey(),
): Promise<void> {
  const owner = currentState(scope);
  const version = ++owner.revision;
  owner.draft = normalizeVoicePreferences({ ...(owner.draft ?? owner.preferences), ...patch });
  syncEffectivePreferences(owner);
  notifyListeners();
  const result = owner.saves
    .then(async () => {
      if (!isCurrent(owner)) return;
      const res = await authenticatedFetch("/v1/settings/voice", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
        retryRateLimited: true,
        replaces: Object.keys(patch).map((field) => `settings:voice:${field}`),
      });
      if (!res.ok) throw await apiErrorFromResponse(res);
      const saved = parseServerPreferences(await res.json());
      if (isCurrent(owner)) {
        owner.preferences = saved;
        owner.preferencesError = null;
        syncEffectivePreferences(owner);
        notifyListeners();
      }
    })
    .finally(() => {
      if (isCurrent(owner) && version === owner.revision) {
        owner.draft = null;
        syncEffectivePreferences(owner);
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
      if (isCurrent(owner) && version === owner.capabilityRevision) {
        if (res.status === 404) {
          owner.capabilities = null;
          owner.capabilitiesError = null;
        } else {
          owner.capabilitiesError = `Failed to load voice capabilities (HTTP ${res.status}).`;
        }
        notifyListeners();
      }
      return null;
    }
    const caps = parseVoiceCapabilities(await res.json());
    if (!isCurrent(owner) || version !== owner.capabilityRevision) return null;
    if (!caps) {
      owner.capabilitiesError = "Server returned invalid voice capabilities.";
      notifyListeners();
      return null;
    }
    owner.capabilities = caps;
    owner.capabilitiesError = null;
    notifyListeners();
    return caps;
  } catch (err) {
    if (isCurrent(owner) && version === owner.capabilityRevision) {
      owner.capabilitiesError =
        err instanceof Error ? err.message : "Could not load voice capabilities.";
      notifyListeners();
    }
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
      retryRateLimited: true,
      replaces: `voice-credential:${providerId}`,
    },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  const caps = parseVoiceCapabilities(await res.json());
  if (!caps) throw new Error("Server returned invalid voice capabilities.");
  if (!isCurrent(owner)) throw new Error("The active voice account changed.");
  owner.capabilityRevision++;
  owner.capabilities = caps;
  owner.capabilitiesError = null;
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
    {
      method: "DELETE",
      retryRateLimited: true,
      replaces: `voice-credential:${providerId}`,
    },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  const caps = parseVoiceCapabilities(await res.json());
  if (!caps) throw new Error("Server returned invalid voice capabilities.");
  if (!isCurrent(owner)) throw new Error("The active voice account changed.");
  owner.capabilityRevision++;
  owner.capabilities = caps;
  owner.capabilitiesError = null;
  notifyListeners();
  return caps;
}
