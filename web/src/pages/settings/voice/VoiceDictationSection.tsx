"use client";

import { useCallback, useEffect, useState } from "react";
import { SettingsGroup } from "@/components/SettingsGroup";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { VoiceProfileCapability, VoiceProviderCapability } from "@/lib/capabilities";
import {
  findProvider,
  isCloudVoiceProvider,
  sttProfileSettings,
  type EffectiveSttSelection,
  type VoicePreferences,
} from "@/lib/voicePreferences";
import {
  VOICE_STT_KEYTERMS_ENTRY,
  VOICE_STT_LANGUAGE_ENTRY,
  VOICE_STT_MODEL_ENTRY,
  VOICE_STT_PROVIDER_ENTRY,
} from "@/pages/settings/search/catalog/voice";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { PresetOrCustomSelect } from "./PresetOrCustomSelect";

export interface VoiceDictationSectionProps {
  prefs: VoicePreferences;
  stt: EffectiveSttSelection;
  sttProviders: readonly VoiceProviderCapability[];
  profiles: readonly VoiceProfileCapability[];
  selectedSttDescriptor: VoiceProviderCapability | undefined;
  customCloudAllowed: boolean;
  sttCustomAllowed: boolean;
  canCustomizeStt: boolean;
  disabled?: boolean;
  onPersistPrefs: (patch: Partial<VoicePreferences>) => Promise<void>;
}

export function VoiceDictationSection({
  prefs,
  stt,
  sttProviders,
  profiles,
  selectedSttDescriptor,
  customCloudAllowed,
  sttCustomAllowed,
  canCustomizeStt,
  disabled = false,
  onPersistPrefs,
}: VoiceDictationSectionProps) {
  const keytermValue = stt.keyterms.join(", ");
  const [languageDraft, setLanguageDraft] = useState(stt.language ?? "");
  const [keytermsDraft, setKeytermsDraft] = useState(keytermValue);

  useEffect(() => {
    setLanguageDraft(stt.language ?? "");
  }, [stt.language]);

  useEffect(() => {
    setKeytermsDraft(keytermValue);
  }, [keytermValue]);

  const commitLanguage = useCallback(() => {
    const cleaned = languageDraft.trim() || null;
    if (!disabled && canCustomizeStt && cleaned !== stt.language) {
      void onPersistPrefs({ stt_language: cleaned });
    }
  }, [canCustomizeStt, disabled, languageDraft, onPersistPrefs, stt.language]);

  const commitKeyterms = useCallback(() => {
    const parsed = keytermsDraft
      .split(",")
      .map((s) => s.trim())
      .filter((s) => s.length > 0 && s.length <= 64);
    const deduped = Array.from(new Set(parsed)).slice(0, 50);
    if (!disabled && canCustomizeStt && deduped.join(", ") !== keytermValue) {
      void onPersistPrefs({ stt_keyterms: deduped });
    }
  }, [canCustomizeStt, disabled, keytermsDraft, keytermValue, onPersistPrefs]);

  return (
    <SettingsGroup title="Dictation (Speech-to-Text)" testId="settings-group-voice-stt">
      {prefs.stt_profile !== "custom" && (
        <div className="mb-3 flex items-center justify-between gap-3">
          <span className="text-sm">
            Profile · {profiles.find((p) => p.id === prefs.stt_profile)?.label ?? prefs.stt_profile}
          </span>
          <Button
            variant="outline"
            size="sm"
            disabled={disabled || !sttCustomAllowed}
            onClick={() =>
              void onPersistPrefs(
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
            disabled={disabled || (prefs.stt_profile !== "custom" && prefs.stt_profile !== "local")}
            value={stt.provider}
            onValueChange={(value) => {
              const desc = findProvider(sttProviders, value);
              void onPersistPrefs({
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
                    (isCloudVoiceProvider(provider.id, provider) && !customCloudAllowed)
                  }
                >
                  {provider.label || provider.id}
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
        (selectedSttDescriptor.models.length > 0 || selectedSttDescriptor.allows_custom_models) && (
          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_STT_MODEL_ENTRY}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <SettingsEntryLabel entry={VOICE_STT_MODEL_ENTRY} />
                <PresetOrCustomSelect
                  disabled={disabled || !canCustomizeStt}
                  value={stt.model ?? ""}
                  options={selectedSttDescriptor.models.map((m) => ({ id: m, label: m }))}
                  allowsCustom={selectedSttDescriptor.allows_custom_models === true}
                  placeholder="Enter provider model ID"
                  customInputAriaLabel="Custom dictation model ID"
                  selectTestId="voice-stt-model-select"
                  customInputTestId="voice-stt-model-custom-input"
                  controlProps={settingsControlProps(VOICE_STT_MODEL_ENTRY)}
                  onCommit={(value) => void onPersistPrefs({ stt_model: value })}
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
                disabled={disabled || !canCustomizeStt}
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
                disabled={disabled || !canCustomizeStt}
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
  );
}
