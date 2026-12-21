"use client";

import { useCallback, useEffect } from "react";
import { toast } from "sonner";
import { Loader2Icon, SquareIcon, Volume2Icon } from "lucide-react";
import { SettingsGroup } from "@/components/SettingsGroup";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { VoiceProfileCapability, VoiceProviderCapability } from "@/lib/capabilities";
import {
  resumeReadAloud,
  startReadAloud,
  stopReadAloud,
  useMessageReadAloudPhase,
} from "@/lib/readAloud";
import {
  effectiveSpeechSpeed,
  findProvider,
  isCloudVoiceProvider,
  ttsProfileSettings,
  type EffectiveTtsSelection,
  type VoicePreferences,
} from "@/lib/voicePreferences";
import {
  VOICE_TTS_MODEL_ENTRY,
  VOICE_TTS_PROVIDER_ENTRY,
  VOICE_TTS_SPEED_ENTRY,
  VOICE_TTS_VOICE_ENTRY,
} from "@/pages/settings/search/catalog/voice";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { PresetOrCustomSelect } from "./PresetOrCustomSelect";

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

export interface VoiceReadAloudSectionProps {
  scope: string;
  prefs: VoicePreferences;
  tts: EffectiveTtsSelection;
  ttsProviders: readonly VoiceProviderCapability[];
  profiles: readonly VoiceProfileCapability[];
  selectedTtsDescriptor: VoiceProviderCapability | undefined;
  customCloudAllowed: boolean;
  ttsCustomAllowed: boolean;
  canCustomizeTts: boolean;
  pendingSaves: number;
  disabled?: boolean;
  onPersistPrefs: (patch: Partial<VoicePreferences>) => Promise<void>;
}

export function VoiceReadAloudSection({
  scope,
  prefs,
  tts,
  ttsProviders,
  profiles,
  selectedTtsDescriptor,
  customCloudAllowed,
  ttsCustomAllowed,
  canCustomizeTts,
  pendingSaves,
  disabled = false,
  onPersistPrefs,
}: VoiceReadAloudSectionProps) {
  const testPhase = useMessageReadAloudPhase(TEST_READ_ALOUD_ID);
  const isTestingAudio = testPhase !== "idle";

  useEffect(() => () => stopReadAloud(TEST_READ_ALOUD_ID), []);

  const speed = tts.speed;
  const speedBounds = {
    min: selectedTtsDescriptor?.min_speed,
    max: selectedTtsDescriptor?.max_speed,
  };
  const selectableSpeeds = SPEED_OPTIONS.filter(
    (opt) =>
      effectiveSpeechSpeed(tts.provider, Number(opt.value), speedBounds) === Number(opt.value),
  );

  const handleTestReadAloud = useCallback(async () => {
    if (testPhase === "ready") {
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
  }, [isTestingAudio, scope, testPhase]);

  return (
    <SettingsGroup title="Read Aloud (Text-to-Speech)" testId="settings-group-voice-tts">
      {prefs.tts_profile !== "custom" && (
        <div className="mb-3 flex items-center justify-between gap-3">
          <span className="text-sm">
            Profile · {profiles.find((p) => p.id === prefs.tts_profile)?.label ?? prefs.tts_profile}
          </span>
          <Button
            variant="outline"
            size="sm"
            disabled={disabled || !ttsCustomAllowed}
            onClick={() =>
              void onPersistPrefs(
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
            disabled={disabled || (prefs.tts_profile !== "custom" && prefs.tts_profile !== "local")}
            value={tts.provider}
            onValueChange={(value) => {
              const desc = findProvider(ttsProviders, value);
              void onPersistPrefs({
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
                      (isCloudVoiceProvider(provider.id, provider) && !customCloudAllowed)
                    }
                  >
                    {provider.label || provider.id}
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
        (selectedTtsDescriptor.models.length > 0 || selectedTtsDescriptor.allows_custom_models) && (
          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_TTS_MODEL_ENTRY}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <SettingsEntryLabel entry={VOICE_TTS_MODEL_ENTRY} />
                <PresetOrCustomSelect
                  disabled={disabled || !canCustomizeTts}
                  value={tts.model ?? ""}
                  options={selectedTtsDescriptor.models.map((m) => ({ id: m, label: m }))}
                  allowsCustom={selectedTtsDescriptor.allows_custom_models === true}
                  placeholder="Enter provider model ID"
                  customInputAriaLabel="Custom read-aloud model ID"
                  selectTestId="voice-tts-model-select"
                  customInputTestId="voice-tts-model-custom-input"
                  controlProps={settingsControlProps(VOICE_TTS_MODEL_ENTRY)}
                  onCommit={(value) => void onPersistPrefs({ tts_model: value })}
                />
              </div>
            </SettingsItem>
          </div>
        )}

      {selectedTtsDescriptor &&
        (selectedTtsDescriptor.voices.length > 0 || selectedTtsDescriptor.allows_custom_voices) && (
          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_TTS_VOICE_ENTRY}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <SettingsEntryLabel entry={VOICE_TTS_VOICE_ENTRY} />
                <PresetOrCustomSelect
                  disabled={disabled || !canCustomizeTts}
                  value={tts.voice ?? ""}
                  options={selectedTtsDescriptor.voices}
                  allowsCustom={selectedTtsDescriptor.allows_custom_voices === true}
                  placeholder="Enter provider voice ID"
                  customInputAriaLabel="Custom read-aloud voice ID"
                  selectTestId="voice-tts-voice-select"
                  customInputTestId="voice-tts-voice-custom-input"
                  controlProps={settingsControlProps(VOICE_TTS_VOICE_ENTRY)}
                  onCommit={(value) => void onPersistPrefs({ tts_voice: value })}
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
              disabled={disabled || !canCustomizeTts}
              onValueChange={(value) => {
                const parsed = Number.parseFloat(value);
                if (Number.isFinite(parsed)) {
                  void onPersistPrefs({ tts_speed: parsed });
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
          {testPhase === "loading" ? (
            <Loader2Icon className="mr-1.5 size-3.5 animate-spin" />
          ) : isTestingAudio && testPhase !== "ready" ? (
            <SquareIcon className="mr-1.5 size-3 fill-current" />
          ) : (
            <Volume2Icon className="mr-1.5 size-3.5" />
          )}
          {isTestingAudio
            ? testPhase === "ready"
              ? "Play prepared audio"
              : "Stop test"
            : "Test read aloud"}
        </Button>
      </div>
    </SettingsGroup>
  );
}
