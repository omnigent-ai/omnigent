"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { toast } from "sonner";
import {
  CheckCircle2Icon,
  CloudIcon,
  KeyRoundIcon,
  Loader2Icon,
  MicIcon,
  RefreshCwIcon,
  ShieldAlertIcon,
  SquareIcon,
  Trash2Icon,
  Volume2Icon,
} from "lucide-react";
import { SettingsGroup } from "@/components/SettingsGroup";
import { SettingsLabel } from "@/components/SettingsLabel";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import type { VoiceProfileCapability } from "@/lib/capabilities";
import { resumeReadAloud, startReadAloud, stopReadAloud, useReadAloudState } from "@/lib/readAloud";
import {
  effectiveSpeechSpeed,
  resolveEffectiveStt,
  resolveEffectiveTts,
  sttProfileSettings,
  ttsProfileSettings,
  useVoiceScope,
  fetchVoiceCapabilities,
  fetchVoiceSettings,
  findProvider,
  isCloudVoiceProvider,
  removeVoiceProviderCredential,
  saveVoiceProviderCredential,
  saveVoiceSettings,
  unavailableReasonText,
  useLiveVoiceCapabilities,
  useVoicePreferences,
  type VoicePreferences,
} from "@/lib/voicePreferences";
import {
  VOICE_CLOUD_OPT_IN_ENTRY,
  VOICE_STT_KEYTERMS_ENTRY,
  VOICE_STT_LANGUAGE_ENTRY,
  VOICE_STT_MODEL_ENTRY,
  VOICE_STT_PROVIDER_ENTRY,
  VOICE_TTS_MODEL_ENTRY,
  VOICE_TTS_PROVIDER_ENTRY,
  VOICE_TTS_SPEED_ENTRY,
  VOICE_TTS_VOICE_ENTRY,
} from "@/pages/settings/search/catalog/voice";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { cn } from "@/lib/utils";

const SPEED_OPTIONS = [
  { value: "0.7", label: "0.7×" },
  { value: "0.75", label: "0.75× (Slower)" },
  { value: "0.9", label: "0.9×" },
  { value: "1", label: "1.0× (Normal)" },
  { value: "1.15", label: "1.15×" },
  { value: "1.2", label: "1.2×" },
  { value: "1.25", label: "1.25× (Brisk)" },
  { value: "1.5", label: "1.5× (Fast)" },
] as const;

const TEST_READ_ALOUD_ID = "settings-voice-test";
const TEST_READ_ALOUD_SAMPLE =
  "Omnigent read aloud is ready. Code blocks and secrets are skipped automatically.";

const CREDENTIAL_HINTS: Record<string, { placeholder: string; note: string }> = {
  openai: {
    placeholder: "sk-…",
    note: "OpenAI Platform API key (supports API orgs linked to ChatGPT Pro credits). Stored write-only in the server secret store.",
  },
  elevenlabs: {
    placeholder: "sk_…",
    note: "ElevenLabs API key (xi-api-key). Stored write-only in the server secret store.",
  },
};

function credentialSourceLabel(source: string | undefined): string | null {
  switch (source) {
    case "keychain":
      return "Saved in server secret store";
    case "env":
      return "From server environment";
    case "config":
      return "From server config";
    case "unavailable":
      return "Credential unavailable";
    default:
      return null;
  }
}

const CUSTOM_OPTION_VALUE = "__custom__";

function PresetOrCustomSelect({
  value,
  options,
  allowsCustom,
  disabled,
  placeholder,
  selectTestId,
  customInputTestId,
  controlProps,
  onCommit,
}: {
  value: string;
  options: readonly { id: string; label: string }[];
  allowsCustom: boolean;
  disabled?: boolean;
  placeholder: string;
  selectTestId: string;
  customInputTestId: string;
  controlProps: Record<string, unknown>;
  onCommit: (next: string) => void;
}) {
  const isPreset = options.some((opt) => opt.id === value);
  const [editingCustom, setEditingCustom] = useState(Boolean(value && !isPreset));
  const [draft, setDraft] = useState(isPreset ? "" : value);

  useEffect(() => {
    const matchesPreset = options.some((opt) => opt.id === value);
    if (value && !matchesPreset) {
      setEditingCustom(true);
      setDraft(value);
    } else if (matchesPreset) {
      setEditingCustom(false);
    }
  }, [options, value]);

  const commitDraft = () => {
    const trimmed = draft.trim();
    if (trimmed && trimmed !== value) {
      onCommit(trimmed);
    }
  };

  const showCustomInput = allowsCustom && editingCustom && !disabled;

  return (
    <div className="flex flex-col items-end gap-2">
      <Select
        disabled={disabled}
        value={editingCustom && allowsCustom ? CUSTOM_OPTION_VALUE : value}
        onValueChange={(next) => {
          if (next === CUSTOM_OPTION_VALUE) {
            setEditingCustom(true);
            setDraft(isPreset ? "" : value);
            return;
          }
          setEditingCustom(false);
          onCommit(next);
        }}
      >
        <SelectTrigger {...controlProps} className="w-60" data-testid={selectTestId}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {options.map((opt) => (
            <SelectItem key={opt.id} value={opt.id}>
              {opt.label}
            </SelectItem>
          ))}
          {allowsCustom && <SelectItem value={CUSTOM_OPTION_VALUE}>Custom ID…</SelectItem>}
        </SelectContent>
      </Select>
      {showCustomInput && (
        <Input
          className="w-60"
          placeholder={placeholder}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onBlur={commitDraft}
          onKeyDown={(e) => {
            if (e.key === "Enter") commitDraft();
          }}
          data-testid={customInputTestId}
        />
      )}
    </div>
  );
}

/**
 * Voice Settings section (``/settings/voice``).
 *
 * Configures provider-neutral Dictation (STT) and Read Aloud (TTS) preferences
 * while keeping API keys strictly server-side. Cloud providers require explicit
 * opt-in and show clear server readiness and data-destination notices.
 */
export function SettingsVoiceSection() {
  const scope = useVoiceScope();
  return <VoiceSettings key={scope} scope={scope} />;
}

function VoiceSettings({ scope }: { scope: string }) {
  const prefs = useVoicePreferences(true);
  const readAloud = useReadAloudState();

  const caps = useLiveVoiceCapabilities();
  const stt = resolveEffectiveStt(prefs, caps);
  const tts = resolveEffectiveTts(prefs, caps);
  const keytermValue = stt.keyterms.join(", ");
  const [refreshing, setRefreshing] = useState(false);
  const [pendingSaves, setPendingSaves] = useState(0);
  const [languageDraft, setLanguageDraft] = useState(stt.language ?? "");
  const [keytermsDraft, setKeytermsDraft] = useState(keytermValue);
  const [editingKeyProvider, setEditingKeyProvider] = useState<string | null>(null);
  const [apiKeyDraft, setApiKeyDraft] = useState("");
  const [keyBusyProvider, setKeyBusyProvider] = useState<string | null>(null);

  useEffect(() => {
    setLanguageDraft(stt.language ?? "");
  }, [stt.language]);

  useEffect(() => {
    setKeytermsDraft(keytermValue);
  }, [keytermValue]);

  useEffect(() => () => stopReadAloud(TEST_READ_ALOUD_ID), []);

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
      const [capabilities, settings] = await Promise.all([
        fetchVoiceCapabilities(),
        fetchVoiceSettings(),
      ]);
      if (!capabilities || !settings) toast.error("Could not load voice settings.");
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
        toast.success(
          `${providerId === "openai" ? "OpenAI" : "ElevenLabs"} API key saved on server.`,
        );
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "Failed to save API key.");
      } finally {
        setKeyBusyProvider(null);
      }
    },
    [apiKeyDraft, scope],
  );

  const handleRemoveApiKey = useCallback(
    async (providerId: string) => {
      setKeyBusyProvider(providerId);
      try {
        await removeVoiceProviderCredential(providerId, scope);
        setApiKeyDraft("");
        setEditingKeyProvider(null);
        toast.success(
          `Saved ${providerId === "openai" ? "OpenAI" : "ElevenLabs"} API key removed.`,
        );
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "Failed to remove API key.");
      } finally {
        setKeyBusyProvider(null);
      }
    },
    [scope],
  );

  const sttProviders = useMemo(() => caps?.transcription_providers ?? [], [caps]);
  const ttsProviders = useMemo(() => caps?.synthesis_providers ?? [], [caps]);
  const profiles = useMemo(() => caps?.profiles ?? [], [caps]);

  const selectedSttDescriptor = useMemo(
    () => findProvider(sttProviders, stt.provider),
    [sttProviders, stt.provider],
  );
  const selectedTtsDescriptor = useMemo(
    () => findProvider(ttsProviders, tts.provider),
    [ttsProviders, tts.provider],
  );

  const cloudPolicyAllows = caps?.allow_cloud === true;
  const sttUsesCloud = isCloudVoiceProvider(stt.provider);
  const ttsUsesCloud = isCloudVoiceProvider(tts.provider);

  const sttCustomAllowed = !sttUsesCloud || caps?.custom_cloud_allowed === true;
  const ttsCustomAllowed = !ttsUsesCloud || caps?.custom_cloud_allowed === true;
  const canCustomizeStt = prefs.stt_profile === "custom" && sttCustomAllowed;
  const canCustomizeTts = prefs.tts_profile === "custom" && ttsCustomAllowed;
  const speed = tts.speed;
  const speedBounds = {
    min: selectedTtsDescriptor?.min_speed,
    max: selectedTtsDescriptor?.max_speed,
  };
  const selectableSpeeds = SPEED_OPTIONS.filter(
    (opt) =>
      effectiveSpeechSpeed(tts.provider, Number(opt.value), speedBounds) === Number(opt.value),
  );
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
        ...(profile.transcription && sttProfileSettings(profile.id, profile.transcription)),
        ...(profile.synthesis && ttsProfileSettings(profile.id, profile.synthesis)),
      });
    },
    [persistPrefs],
  );

  const commitLanguage = useCallback(() => {
    const cleaned = languageDraft.trim() || null;
    if (canCustomizeStt && cleaned !== stt.language) {
      void persistPrefs({ stt_language: cleaned });
    }
  }, [canCustomizeStt, languageDraft, persistPrefs, stt.language]);

  const commitKeyterms = useCallback(() => {
    const parsed = keytermsDraft
      .split(",")
      .map((s) => s.trim())
      .filter((s) => s.length > 0 && s.length <= 64);
    const deduped = Array.from(new Set(parsed)).slice(0, 50);
    if (canCustomizeStt && deduped.join(", ") !== keytermValue) {
      void persistPrefs({ stt_keyterms: deduped });
    }
  }, [canCustomizeStt, keytermsDraft, persistPrefs, keytermValue]);

  const isTestingAudio = readAloud.activeId === TEST_READ_ALOUD_ID;
  const handleTestReadAloud = useCallback(async () => {
    if (isTestingAudio && readAloud.phase === "ready") {
      const result = await resumeReadAloud(TEST_READ_ALOUD_ID);
      if (!result.ok && result.error) toast.error(result.error);
      return;
    }
    if (isTestingAudio) {
      stopReadAloud(TEST_READ_ALOUD_ID);
      return;
    }
    const result = await startReadAloud(TEST_READ_ALOUD_ID, TEST_READ_ALOUD_SAMPLE, scope);
    if (!result.ok && result.error) {
      toast.error(result.error);
    }
  }, [isTestingAudio, readAloud.phase, scope]);

  return (
    <div className="py-8" data-testid="settings-voice-section">
      <div className="mb-6 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-foreground">Voice</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Configure speech-to-text dictation and read-aloud synthesis. Credentials remain on the
            server. OpenAI and ElevenLabs require opt-in. Browser dictation may send audio to the
            browser’s speech service.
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

      {/* Server Provider Status */}
      <SettingsGroup title="Server providers" testId="settings-group-voice-status">
        <div className="grid gap-2.5 sm:grid-cols-2" data-testid="voice-provider-status-grid">
          {Array.from(
            new Set([...sttProviders, ...ttsProviders].map((provider) => provider.id)),
          ).map((pid) => {
            const dictation = findProvider(sttProviders, pid);
            const synthesis = findProvider(ttsProviders, pid);
            const item =
              synthesis?.available && !dictation?.available ? synthesis : (dictation ?? synthesis);
            if (!item) return null;
            const ready = item.available;
            const roles: string[] = [];
            if (dictation)
              roles.push(
                `Dictation · ${dictation.data_destination}${ready && !dictation.available ? " (Unavailable)" : ""}`,
              );
            if (synthesis)
              roles.push(
                `Read aloud · ${synthesis.data_destination}${ready && !synthesis.available ? " (Unavailable)" : ""}`,
              );
            return (
              <div
                key={pid}
                data-testid={`voice-provider-status-${pid}`}
                className="flex flex-col gap-1 rounded-lg border border-border bg-muted/20 px-3 py-2.5"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="flex items-center gap-1.5 text-sm font-medium text-foreground">
                    {item.external_data ? (
                      <CloudIcon className="size-3.5 text-muted-foreground" />
                    ) : (
                      <MicIcon className="size-3.5 text-muted-foreground" />
                    )}
                    {item.label}
                  </span>
                  <span
                    className={cn(
                      "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium",
                      ready
                        ? "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300"
                        : "bg-muted text-muted-foreground",
                    )}
                  >
                    {ready && <CheckCircle2Icon className="size-3" />}
                    {ready ? "Ready" : "Unavailable"}
                  </span>
                </div>
                <p className="text-xs text-muted-foreground">{roles.join(" / ")}</p>
                {credentialSourceLabel(item.credential_source) && (
                  <p className="text-xs text-muted-foreground">
                    {credentialSourceLabel(item.credential_source)}
                  </p>
                )}
                {!ready && (
                  <p className="text-xs text-muted-foreground">
                    {unavailableReasonText(item.unavailable_reason, pid)}
                  </p>
                )}
                {item.external_data && item.can_manage_credentials && (
                  <div className="mt-1.5 border-t border-border/60 pt-2">
                    {editingKeyProvider === pid &&
                    caps?.enabled &&
                    cloudPolicyAllows &&
                    item.credential_source !== "config" ? (
                      <div className="flex flex-col gap-2">
                        <Input
                          type="password"
                          autoComplete="off"
                          spellCheck={false}
                          placeholder={CREDENTIAL_HINTS[pid]?.placeholder ?? "Paste API key"}
                          value={apiKeyDraft}
                          onChange={(e) => setApiKeyDraft(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") void handleSaveApiKey(pid);
                            if (e.key === "Escape") {
                              setEditingKeyProvider(null);
                              setApiKeyDraft("");
                            }
                          }}
                          disabled={keyBusyProvider === pid}
                          data-testid={`voice-api-key-input-${pid}`}
                        />
                        <p className="text-[11px] text-muted-foreground">
                          {CREDENTIAL_HINTS[pid]?.note}
                        </p>
                        <div className="flex items-center gap-2">
                          <Button
                            type="button"
                            size="sm"
                            disabled={keyBusyProvider === pid || apiKeyDraft.trim().length < 8}
                            onClick={() => void handleSaveApiKey(pid)}
                            data-testid={`voice-api-key-save-${pid}`}
                          >
                            {keyBusyProvider === pid ? "Saving…" : "Save key"}
                          </Button>
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            disabled={keyBusyProvider === pid}
                            onClick={() => {
                              setEditingKeyProvider(null);
                              setApiKeyDraft("");
                            }}
                          >
                            Cancel
                          </Button>
                        </div>
                      </div>
                    ) : (
                      <div className="flex flex-wrap items-center gap-2">
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={
                            !caps?.enabled ||
                            !cloudPolicyAllows ||
                            keyBusyProvider === pid ||
                            item.credential_source === "config"
                          }
                          onClick={() => {
                            setEditingKeyProvider(pid);
                            setApiKeyDraft("");
                          }}
                          data-testid={`voice-api-key-configure-${pid}`}
                        >
                          <KeyRoundIcon className="mr-1.5 size-3.5" />
                          {ready ? "Replace API key" : "Configure API key"}
                        </Button>
                        {item.has_stored_credential && (
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            disabled={keyBusyProvider === pid}
                            onClick={() => void handleRemoveApiKey(pid)}
                            data-testid={`voice-api-key-remove-${pid}`}
                          >
                            <Trash2Icon className="mr-1 size-3.5" />
                            Remove saved key
                          </Button>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>

        {profiles.length > 0 && (profiles.length > 1 || profiles[0].id !== selectedProfile) && (
          <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
            <SettingsLabel
              label="Server voice profile"
              description="Apply a server-defined preset combining dictation and read-aloud settings."
            />
            <Select
              value={selectedProfile ?? ""}
              onValueChange={(value) => {
                const chosen = profiles.find((p) => p.id === value);
                if (chosen) applyProfile(chosen);
              }}
            >
              <SelectTrigger className="w-56" data-testid="voice-profile-select">
                <SelectValue placeholder="Choose profile" />
              </SelectTrigger>
              <SelectContent>
                {profiles.map((p) => (
                  <SelectItem key={p.id} value={p.id}>
                    {p.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        )}
      </SettingsGroup>

      {/* Privacy & Cloud Opt-In */}
      <div className="mt-6">
        <SettingsGroup title="Privacy & cloud opt-in" testId="settings-group-voice-privacy">
          <SettingsItem entry={VOICE_CLOUD_OPT_IN_ENTRY}>
            <div className="flex items-start justify-between gap-4">
              <SettingsEntryLabel entry={VOICE_CLOUD_OPT_IN_ENTRY} />
              <Switch
                {...settingsControlProps(VOICE_CLOUD_OPT_IN_ENTRY)}
                data-testid="voice-cloud-opt-in-switch"
                disabled={!cloudPolicyAllows}
                checked={cloudPolicyAllows && prefs.cloud_opt_in}
                onCheckedChange={(checked) => void persistPrefs({ cloud_opt_in: checked })}
              />
            </div>
            {!cloudPolicyAllows && (
              <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
                <ShieldAlertIcon className="size-3.5 shrink-0" />
                This server is running in local-only voice mode (cloud speech disabled by policy).
              </p>
            )}
            {(sttUsesCloud || ttsUsesCloud) && !prefs.cloud_opt_in && cloudPolicyAllows && (
              <p
                className="mt-2 flex items-center gap-1.5 text-xs text-amber-700 dark:text-amber-300"
                data-testid="voice-cloud-opt-in-warning"
              >
                <ShieldAlertIcon className="size-3.5 shrink-0" />
                Cloud opt-in is currently off. Turn it on above before using OpenAI or ElevenLabs.
              </p>
            )}
          </SettingsItem>
        </SettingsGroup>
      </div>

      {/* Dictation (STT) */}
      <div className="mt-6">
        <SettingsGroup title="Dictation (Speech-to-Text)" testId="settings-group-voice-stt">
          {prefs.stt_profile !== "custom" && (
            <div className="mb-3 flex items-center justify-between gap-3">
              <span className="text-sm">
                Profile ·{" "}
                {profiles.find((p) => p.id === prefs.stt_profile)?.label ?? prefs.stt_profile}
              </span>
              <Button
                variant="outline"
                size="sm"
                disabled={!sttCustomAllowed}
                onClick={() =>
                  void persistPrefs(
                    sttProfileSettings("custom", {
                      provider: stt.provider,
                      model: stt.model ?? undefined,
                      language: stt.language ?? undefined,
                      keyterms: stt.keyterms,
                    }),
                  )
                }
                data-testid="voice-stt-custom"
              >
                Customize dictation
              </Button>
            </div>
          )}
          <SettingsItem entry={VOICE_STT_PROVIDER_ENTRY}>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <SettingsEntryLabel entry={VOICE_STT_PROVIDER_ENTRY} />
              <Select
                disabled={prefs.stt_profile !== "custom" && prefs.stt_profile !== "local"}
                value={stt.provider}
                onValueChange={(value) => {
                  const desc = findProvider(sttProviders, value);
                  void persistPrefs({
                    stt_profile: "custom",
                    stt_provider: value,
                    stt_model: desc?.default_model ?? null,
                  });
                }}
              >
                <SelectTrigger
                  {...settingsControlProps(VOICE_STT_PROVIDER_ENTRY)}
                  className="w-60"
                  data-testid="voice-stt-provider-select"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="auto">Auto (Browser speech service or server)</SelectItem>
                  {sttProviders.map((provider) => (
                    <SelectItem
                      key={provider.id}
                      value={provider.id}
                      disabled={
                        !provider.available ||
                        (isCloudVoiceProvider(provider.id) && !caps?.custom_cloud_allowed)
                      }
                    >
                      {provider.label}
                      {!provider.available ? " (Unavailable)" : ""}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            {stt.provider === "auto" || stt.provider === "browser" ? (
              <p className="mt-2 text-xs text-muted-foreground">
                Your browser may send microphone audio to its speech service.
              </p>
            ) : (
              selectedSttDescriptor?.external_data && (
                <p className="mt-2 text-xs text-muted-foreground">
                  Audio streams to {selectedSttDescriptor.data_destination} while you record.
                  {stt.provider === "elevenlabs" &&
                    " ElevenLabs applies your account’s retention settings unless Zero Retention is enabled."}
                </p>
              )
            )}
          </SettingsItem>

          {selectedSttDescriptor &&
            (selectedSttDescriptor.models.length > 0 ||
              selectedSttDescriptor.allows_custom_models) && (
              <div className="mt-4 border-t border-border pt-4">
                <SettingsItem entry={VOICE_STT_MODEL_ENTRY}>
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <SettingsEntryLabel entry={VOICE_STT_MODEL_ENTRY} />
                    <PresetOrCustomSelect
                      disabled={!canCustomizeStt}
                      value={stt.model ?? ""}
                      options={selectedSttDescriptor.models.map((m) => ({ id: m, label: m }))}
                      allowsCustom={selectedSttDescriptor.allows_custom_models === true}
                      placeholder="Enter provider model ID"
                      selectTestId="voice-stt-model-select"
                      customInputTestId="voice-stt-model-custom-input"
                      controlProps={settingsControlProps(VOICE_STT_MODEL_ENTRY)}
                      onCommit={(value) => void persistPrefs({ stt_model: value })}
                    />
                  </div>
                </SettingsItem>
              </div>
            )}

          {selectedSttDescriptor?.supports_language && (
            <div className="mt-4 border-t border-border pt-4">
              <SettingsItem entry={VOICE_STT_LANGUAGE_ENTRY}>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <SettingsEntryLabel entry={VOICE_STT_LANGUAGE_ENTRY} />
                  <Input
                    {...settingsControlProps(VOICE_STT_LANGUAGE_ENTRY)}
                    className="w-60"
                    placeholder="Auto (e.g. en, en-GB)"
                    disabled={!canCustomizeStt}
                    value={languageDraft}
                    onChange={(e) => setLanguageDraft(e.target.value)}
                    onBlur={commitLanguage}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") commitLanguage();
                    }}
                    data-testid="voice-stt-language-input"
                  />
                </div>
              </SettingsItem>
            </div>
          )}

          {selectedSttDescriptor?.supports_keyterms && (
            <div className="mt-4 border-t border-border pt-4">
              <SettingsItem entry={VOICE_STT_KEYTERMS_ENTRY}>
                <div className="flex flex-col gap-2">
                  <SettingsEntryLabel entry={VOICE_STT_KEYTERMS_ENTRY} />
                  <Input
                    {...settingsControlProps(VOICE_STT_KEYTERMS_ENTRY)}
                    placeholder="e.g. Omnigent, Keel, pytest, FastAPI, WebRTC"
                    disabled={!canCustomizeStt}
                    value={keytermsDraft}
                    onChange={(e) => setKeytermsDraft(e.target.value)}
                    onBlur={commitKeyterms}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") commitKeyterms();
                    }}
                    data-testid="voice-stt-keyterms-input"
                  />
                </div>
              </SettingsItem>
            </div>
          )}
        </SettingsGroup>
      </div>

      {/* Read Aloud (TTS) */}
      <div className="mt-6">
        <SettingsGroup title="Read Aloud (Text-to-Speech)" testId="settings-group-voice-tts">
          {prefs.tts_profile !== "custom" && (
            <div className="mb-3 flex items-center justify-between gap-3">
              <span className="text-sm">
                Profile ·{" "}
                {profiles.find((p) => p.id === prefs.tts_profile)?.label ?? prefs.tts_profile}
              </span>
              <Button
                variant="outline"
                size="sm"
                disabled={!ttsCustomAllowed}
                onClick={() =>
                  void persistPrefs(
                    ttsProfileSettings("custom", {
                      provider: tts.provider,
                      model: tts.model ?? undefined,
                      voice: tts.voice ?? undefined,
                      speed: tts.speed,
                    }),
                  )
                }
                data-testid="voice-tts-custom"
              >
                Customize read aloud
              </Button>
            </div>
          )}
          <SettingsItem entry={VOICE_TTS_PROVIDER_ENTRY}>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <SettingsEntryLabel entry={VOICE_TTS_PROVIDER_ENTRY} />
              <Select
                disabled={prefs.tts_profile !== "custom" && prefs.tts_profile !== "local"}
                value={tts.provider}
                onValueChange={(value) => {
                  const desc = findProvider(ttsProviders, value);
                  void persistPrefs({
                    tts_profile: "custom",
                    tts_provider: value,
                    tts_model: desc?.default_model ?? null,
                    tts_voice: desc?.default_voice ?? null,
                  });
                }}
              >
                <SelectTrigger
                  {...settingsControlProps(VOICE_TTS_PROVIDER_ENTRY)}
                  className="w-60"
                  data-testid="voice-tts-provider-select"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {ttsProviders.length > 0 ? (
                    ttsProviders.map((provider) => (
                      <SelectItem
                        key={provider.id}
                        value={provider.id}
                        disabled={
                          !provider.available ||
                          (isCloudVoiceProvider(provider.id) && !caps?.custom_cloud_allowed)
                        }
                      >
                        {provider.label}
                        {!provider.available ? " (Unavailable)" : ""}
                      </SelectItem>
                    ))
                  ) : (
                    <SelectItem value="browser">Browser Speech Synthesis</SelectItem>
                  )}
                </SelectContent>
              </Select>
            </div>
          </SettingsItem>

          {selectedTtsDescriptor &&
            (selectedTtsDescriptor.models.length > 0 ||
              selectedTtsDescriptor.allows_custom_models) && (
              <div className="mt-4 border-t border-border pt-4">
                <SettingsItem entry={VOICE_TTS_MODEL_ENTRY}>
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <SettingsEntryLabel entry={VOICE_TTS_MODEL_ENTRY} />
                    <PresetOrCustomSelect
                      disabled={!canCustomizeTts}
                      value={tts.model ?? ""}
                      options={selectedTtsDescriptor.models.map((m) => ({ id: m, label: m }))}
                      allowsCustom={selectedTtsDescriptor.allows_custom_models === true}
                      placeholder="Enter provider model ID"
                      selectTestId="voice-tts-model-select"
                      customInputTestId="voice-tts-model-custom-input"
                      controlProps={settingsControlProps(VOICE_TTS_MODEL_ENTRY)}
                      onCommit={(value) => void persistPrefs({ tts_model: value })}
                    />
                  </div>
                </SettingsItem>
              </div>
            )}

          {selectedTtsDescriptor &&
            (selectedTtsDescriptor.voices.length > 0 ||
              selectedTtsDescriptor.allows_custom_voices) && (
              <div className="mt-4 border-t border-border pt-4">
                <SettingsItem entry={VOICE_TTS_VOICE_ENTRY}>
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <SettingsEntryLabel entry={VOICE_TTS_VOICE_ENTRY} />
                    <PresetOrCustomSelect
                      disabled={!canCustomizeTts}
                      value={tts.voice ?? ""}
                      options={selectedTtsDescriptor.voices}
                      allowsCustom={selectedTtsDescriptor.allows_custom_voices === true}
                      placeholder="Enter provider voice ID"
                      selectTestId="voice-tts-voice-select"
                      customInputTestId="voice-tts-voice-custom-input"
                      controlProps={settingsControlProps(VOICE_TTS_VOICE_ENTRY)}
                      onCommit={(value) => void persistPrefs({ tts_voice: value })}
                    />
                  </div>
                </SettingsItem>
              </div>
            )}

          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_TTS_SPEED_ENTRY}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <SettingsEntryLabel entry={VOICE_TTS_SPEED_ENTRY} />
                <Select
                  value={String(speed)}
                  disabled={!canCustomizeTts}
                  onValueChange={(value) => {
                    const parsed = Number.parseFloat(value);
                    if (Number.isFinite(parsed)) {
                      void persistPrefs({ tts_speed: parsed });
                    }
                  }}
                >
                  <SelectTrigger
                    {...settingsControlProps(VOICE_TTS_SPEED_ENTRY)}
                    className="w-60"
                    data-testid="voice-tts-speed-select"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {!selectableSpeeds.some((opt) => Number(opt.value) === speed) && (
                      <SelectItem value={String(speed)}>{speed}×</SelectItem>
                    )}
                    {selectableSpeeds.map((opt) => (
                      <SelectItem key={opt.value} value={opt.value}>
                        {opt.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </SettingsItem>
          </div>

          <div className="mt-4 flex items-center justify-between gap-3 border-t border-border pt-4">
            <span className="text-xs text-muted-foreground">
              {pendingSaves > 0
                ? "Saving preferences…"
                : "Preferences apply immediately to dictation and read aloud."}
            </span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={pendingSaves > 0 && !isTestingAudio}
              onClick={() => void handleTestReadAloud()}
              data-testid="voice-tts-test-button"
            >
              {isTestingAudio && readAloud.phase === "loading" ? (
                <Loader2Icon className="mr-1.5 size-3.5 animate-spin" />
              ) : isTestingAudio && readAloud.phase !== "ready" ? (
                <SquareIcon className="mr-1.5 size-3 fill-current" />
              ) : (
                <Volume2Icon className="mr-1.5 size-3.5" />
              )}
              {isTestingAudio
                ? readAloud.phase === "ready"
                  ? "Play prepared audio"
                  : "Stop test"
                : "Test read aloud"}
            </Button>
          </div>
        </SettingsGroup>
      </div>
    </div>
  );
}
