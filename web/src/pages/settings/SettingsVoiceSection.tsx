"use client";

import { useCallback, useMemo, useState } from "react";
import { toast } from "sonner";
import { AlertCircleIcon, InfoIcon, RefreshCwIcon, ShieldAlertIcon } from "lucide-react";
import { SettingsGroup } from "@/components/SettingsGroup";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import type { VoiceProfileCapability } from "@/lib/capabilities";
import {
  fetchVoiceCapabilities,
  fetchVoiceSettings,
  findProvider,
  getVoiceConfigStatus,
  hasPendingVoiceSave,
  isCloudVoiceProvider,
  removeVoiceProviderCredential,
  resolveEffectiveStt,
  resolveEffectiveTts,
  saveVoiceProviderCredential,
  saveVoiceSettings,
  selectLiveConversationProvider,
  sttProfileSettings,
  ttsProfileSettings,
  useLiveVoiceCapabilities,
  useVoiceConfigStatus,
  useVoicePreferences,
  useVoiceScope,
  type VoicePreferences,
} from "@/lib/voicePreferences";
import { VOICE_CLOUD_OPT_IN_ENTRY } from "@/pages/settings/search/catalog/voice";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { cn } from "@/lib/utils";
import { VoiceConversationSection } from "./voice/VoiceConversationSection";
import { VoiceDictationSection } from "./voice/VoiceDictationSection";
import { VoiceProviderStatusGrid } from "./voice/VoiceProviderStatusGrid";
import { VoiceReadAloudSection } from "./voice/VoiceReadAloudSection";

/**
 * Voice Settings section (``/settings/voice``).
 *
 * Configures provider-neutral Dictation (STT), Read Aloud (TTS), and Voice
 * Conversation preferences while keeping API keys strictly server-side. Cloud
 * providers require explicit opt-in and show clear server readiness and
 * data-destination notices.
 */
export function SettingsVoiceSection() {
  const scope = useVoiceScope();
  return <VoiceSettings key={scope} scope={scope} />;
}

function VoiceSettings({ scope }: { scope: string }) {
  const prefs = useVoicePreferences(true);
  const caps = useLiveVoiceCapabilities();
  const configStatus = useVoiceConfigStatus();
  const stt = resolveEffectiveStt(prefs, caps);
  const tts = resolveEffectiveTts(prefs, caps);

  const [refreshing, setRefreshing] = useState(false);
  const [pendingSaves, setPendingSaves] = useState(0);
  const [editingKeyProvider, setEditingKeyProvider] = useState<string | null>(null);
  const [apiKeyDraft, setApiKeyDraft] = useState("");
  const [keyBusyProvider, setKeyBusyProvider] = useState<string | null>(null);

  const sttProviders = useMemo(() => caps?.transcription_providers ?? [], [caps]);
  const ttsProviders = useMemo(() => caps?.synthesis_providers ?? [], [caps]);
  const conversationProviders = useMemo(() => caps?.conversation_providers ?? [], [caps]);
  const profiles = useMemo(() => caps?.profiles ?? [], [caps]);

  const selectedSttDescriptor = useMemo(
    () => findProvider(sttProviders, stt.provider),
    [sttProviders, stt.provider],
  );
  const selectedTtsDescriptor = useMemo(
    () => findProvider(ttsProviders, tts.provider),
    [ttsProviders, tts.provider],
  );
  const { provider: liveProviderId, descriptor: liveDescriptor } = useMemo(
    () => selectLiveConversationProvider(caps, prefs.conversation_profile),
    [caps, prefs.conversation_profile],
  );

  const providerLabel = useCallback(
    (providerId: string) =>
      findProvider(sttProviders, providerId)?.label ||
      findProvider(ttsProviders, providerId)?.label ||
      findProvider(conversationProviders, providerId)?.label ||
      providerId,
    [conversationProviders, sttProviders, ttsProviders],
  );

  const persistPrefs = useCallback(
    async (patch: Partial<VoicePreferences>) => {
      setPendingSaves((count) => count + 1);
      try {
        await saveVoiceSettings(patch, scope);
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "Could not save voice settings.");
      } finally {
        setPendingSaves((count) => count - 1);
      }
    },
    [scope],
  );

  const refreshCapabilities = useCallback(async () => {
    setRefreshing(true);
    try {
      const saveInFlight = hasPendingVoiceSave();
      const [capabilities, settings] = await Promise.all([
        fetchVoiceCapabilities(),
        saveInFlight ? Promise.resolve(null) : fetchVoiceSettings(),
      ]);
      const statusAfter = getVoiceConfigStatus();
      if (statusAfter !== "unsupported" && (!capabilities || (!saveInFlight && !settings))) {
        toast.error("Could not load voice settings.");
      }
    } finally {
      setRefreshing(false);
    }
  }, []);

  const handleSaveApiKey = useCallback(
    async (providerId: string) => {
      const trimmed = apiKeyDraft.trim();
      if (trimmed.length < 8) {
        toast.error("API key looks too short.");
        return;
      }
      setKeyBusyProvider(providerId);
      try {
        await saveVoiceProviderCredential(providerId, trimmed, scope);
        setApiKeyDraft("");
        setEditingKeyProvider(null);
        toast.success(`${providerLabel(providerId)} API key saved on server.`);
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "Failed to save API key.");
      } finally {
        setKeyBusyProvider(null);
      }
    },
    [apiKeyDraft, providerLabel, scope],
  );

  const handleRemoveApiKey = useCallback(
    async (providerId: string) => {
      setKeyBusyProvider(providerId);
      try {
        await removeVoiceProviderCredential(providerId, scope);
        setApiKeyDraft("");
        setEditingKeyProvider(null);
        toast.success(`Saved ${providerLabel(providerId)} API key removed.`);
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "Failed to remove API key.");
      } finally {
        setKeyBusyProvider(null);
      }
    },
    [providerLabel, scope],
  );

  const liveProfiles = profiles.filter((profile) => Boolean(profile.conversation));
  const cloudPolicyAllows = caps?.allow_cloud === true;
  const customCloudAllowed = caps?.custom_cloud_allowed === true;
  const sttUsesCloud = isCloudVoiceProvider(stt.provider, selectedSttDescriptor);
  const ttsUsesCloud = isCloudVoiceProvider(tts.provider, selectedTtsDescriptor);
  const conversationUsesCloud =
    prefs.conversation_mode === "live" && isCloudVoiceProvider(liveProviderId, liveDescriptor);
  const sttCustomAllowed = !sttUsesCloud || customCloudAllowed;
  const ttsCustomAllowed = !ttsUsesCloud || customCloudAllowed;
  const canCustomizeStt = prefs.stt_profile === "custom" && sttCustomAllowed;
  const canCustomizeTts = prefs.tts_profile === "custom" && ttsCustomAllowed;
  const canCustomizeLive = prefs.conversation_profile === "custom" && customCloudAllowed;
  const settingsUnavailable = configStatus === "unsupported" || configStatus === "error";

  const selectedProfile = profiles.find(
    (profile) =>
      profile.id === prefs.stt_profile &&
      profile.id === prefs.tts_profile &&
      profile.transcription?.provider === prefs.stt_provider &&
      profile.synthesis?.provider === prefs.tts_provider,
  )?.id;

  const applyProfile = useCallback(
    (profile: VoiceProfileCapability) => {
      void persistPrefs({
        ...(profile.conversation && { conversation_profile: profile.id }),
        ...(profile.transcription && sttProfileSettings(profile.id, profile.transcription)),
        ...(profile.synthesis && ttsProfileSettings(profile.id, profile.synthesis)),
      });
    },
    [persistPrefs],
  );

  return (
    <div className="py-8" data-testid="settings-voice-section">
      <div className="mb-6 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-foreground">Voice</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Configure speech-to-text dictation, read-aloud synthesis, and voice conversations.
            Credentials remain on the server. OpenAI and ElevenLabs require opt-in. Browser
            dictation may send audio to the browser’s speech service.
          </p>
        </div>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={refreshing}
          onClick={() => void refreshCapabilities()}
          data-testid="voice-refresh-capabilities"
        >
          <RefreshCwIcon className={cn("mr-1.5 size-3.5", refreshing && "animate-spin")} />
          Refresh status
        </Button>
      </div>

      {configStatus === "unsupported" && (
        <div
          className="mb-6 flex items-start gap-2.5 rounded-lg border border-border bg-muted/30 px-4 py-3 text-sm text-muted-foreground"
          data-testid="voice-config-unsupported"
        >
          <InfoIcon className="mt-0.5 size-4 shrink-0" />
          <p>
            This server does not support server-managed voice settings or providers. Local browser
            dictation and read-aloud remain available where supported by your browser.
          </p>
        </div>
      )}

      {configStatus === "error" && (
        <div
          role="alert"
          className="mb-6 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive"
          data-testid="voice-config-error"
        >
          <span className="flex items-center gap-2">
            <AlertCircleIcon className="size-4 shrink-0" />
            Could not load voice settings from the server. Check your connection and try again.
          </span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={refreshing}
            onClick={() => void refreshCapabilities()}
            data-testid="voice-config-retry"
          >
            Retry
          </Button>
        </div>
      )}

      <VoiceProviderStatusGrid
        sttProviders={sttProviders}
        ttsProviders={ttsProviders}
        conversationProviders={conversationProviders}
        profiles={profiles}
        selectedProfile={selectedProfile}
        voiceEnabled={caps?.enabled === true}
        cloudPolicyAllows={cloudPolicyAllows}
        editingKeyProvider={editingKeyProvider}
        apiKeyDraft={apiKeyDraft}
        keyBusyProvider={keyBusyProvider}
        onStartEditKey={(pid) => {
          setEditingKeyProvider(pid);
          setApiKeyDraft("");
        }}
        onCancelEditKey={() => {
          setEditingKeyProvider(null);
          setApiKeyDraft("");
        }}
        onApiKeyDraftChange={setApiKeyDraft}
        onSaveApiKey={(pid) => void handleSaveApiKey(pid)}
        onRemoveApiKey={(pid) => void handleRemoveApiKey(pid)}
        onApplyProfile={applyProfile}
      />

      <div className="mt-6">
        <SettingsGroup title="Privacy & cloud opt-in" testId="settings-group-voice-privacy">
          <SettingsItem entry={VOICE_CLOUD_OPT_IN_ENTRY}>
            <div className="flex items-start justify-between gap-4">
              <SettingsEntryLabel entry={VOICE_CLOUD_OPT_IN_ENTRY} />
              <Switch
                {...settingsControlProps(VOICE_CLOUD_OPT_IN_ENTRY)}
                data-testid="voice-cloud-opt-in-switch"
                disabled={configStatus !== "ready" || !cloudPolicyAllows}
                checked={cloudPolicyAllows && prefs.cloud_opt_in}
                onCheckedChange={(checked) => void persistPrefs({ cloud_opt_in: checked })}
              />
            </div>
            {configStatus === "ready" && !cloudPolicyAllows && (
              <p
                className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground"
                data-testid="voice-local-only-policy-notice"
              >
                <ShieldAlertIcon className="size-3.5 shrink-0" />
                This server is running in local-only voice mode (cloud speech disabled by policy).
              </p>
            )}
            {(sttUsesCloud || ttsUsesCloud || conversationUsesCloud) &&
              !prefs.cloud_opt_in &&
              cloudPolicyAllows && (
                <p
                  className="mt-2 flex items-center gap-1.5 text-xs text-amber-700 dark:text-amber-300"
                  data-testid="voice-cloud-opt-in-warning"
                >
                  <ShieldAlertIcon className="size-3.5 shrink-0" />
                  Cloud opt-in is currently off. Turn it on above before using cloud voice
                  providers.
                </p>
              )}
          </SettingsItem>
        </SettingsGroup>
      </div>

      <div className="mt-6">
        <VoiceDictationSection
          prefs={prefs}
          stt={stt}
          sttProviders={sttProviders}
          profiles={profiles}
          selectedSttDescriptor={selectedSttDescriptor}
          customCloudAllowed={customCloudAllowed}
          sttCustomAllowed={sttCustomAllowed}
          canCustomizeStt={canCustomizeStt}
          disabled={settingsUnavailable}
          onPersistPrefs={persistPrefs}
        />
      </div>

      <div className="mt-6">
        <VoiceReadAloudSection
          scope={scope}
          prefs={prefs}
          tts={tts}
          ttsProviders={ttsProviders}
          profiles={profiles}
          selectedTtsDescriptor={selectedTtsDescriptor}
          customCloudAllowed={customCloudAllowed}
          ttsCustomAllowed={ttsCustomAllowed}
          canCustomizeTts={canCustomizeTts}
          pendingSaves={pendingSaves}
          disabled={settingsUnavailable}
          onPersistPrefs={persistPrefs}
        />
      </div>

      <div className="mt-6">
        <VoiceConversationSection
          prefs={prefs}
          caps={caps}
          liveDescriptor={liveDescriptor}
          liveProfiles={liveProfiles}
          customCloudAllowed={customCloudAllowed}
          canCustomizeLive={canCustomizeLive}
          disabled={settingsUnavailable}
          onPersistPrefs={persistPrefs}
        />
      </div>
    </div>
  );
}
