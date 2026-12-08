"use client";

import { useCallback, useEffect, useState } from "react";
import { SettingsGroup } from "@/components/SettingsGroup";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import type {
  VoiceCapabilities,
  VoiceProfileCapability,
  VoiceProviderCapability,
} from "@/lib/capabilities";
import {
  MAX_CONVERSATION_INSTRUCTIONS_CHARS,
  normalizeConversationInstructions,
  resolveLiveAutoDispatchAllowed,
  type VoicePreferences,
  type VoicePreferencesPatch,
} from "@/lib/voicePreferences";
import {
  VOICE_CONVERSATION_INSTRUCTIONS_ENTRY,
  VOICE_CONVERSATION_LIVE_DISPATCH_ENTRY,
  VOICE_CONVERSATION_MODE_ENTRY,
  VOICE_CONVERSATION_MODEL_ENTRY,
  VOICE_CONVERSATION_PROFILE_ENTRY,
  VOICE_CONVERSATION_TURN_MODE_ENTRY,
  VOICE_CONVERSATION_VOICE_ENTRY,
} from "@/pages/settings/search/catalog/voice";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { PresetOrCustomSelect } from "./PresetOrCustomSelect";

export interface VoiceConversationSectionProps {
  prefs: VoicePreferences;
  caps?: VoiceCapabilities | null;
  liveDescriptor: VoiceProviderCapability | undefined;
  liveProfiles: readonly VoiceProfileCapability[];
  customCloudAllowed: boolean;
  canCustomizeLive: boolean;
  disabled: boolean;
  onPersistPrefs: (patch: VoicePreferencesPatch) => Promise<void>;
}

export function VoiceConversationSection({
  prefs,
  caps = null,
  liveDescriptor,
  liveProfiles,
  customCloudAllowed,
  canCustomizeLive,
  disabled,
  onPersistPrefs,
}: VoiceConversationSectionProps) {
  const [instructionsDraft, setInstructionsDraft] = useState(prefs.conversation_instructions ?? "");

  useEffect(() => {
    setInstructionsDraft(prefs.conversation_instructions ?? "");
  }, [prefs.conversation_instructions]);

  const commitInstructions = useCallback(() => {
    const cleaned = normalizeConversationInstructions(instructionsDraft);
    setInstructionsDraft(cleaned ?? "");
    if (canCustomizeLive && cleaned !== prefs.conversation_instructions) {
      void onPersistPrefs({ conversation_instructions: cleaned });
    }
  }, [canCustomizeLive, instructionsDraft, onPersistPrefs, prefs.conversation_instructions]);

  const liveAvailable = liveDescriptor?.available === true;
  const liveAutoDispatchAllowed = resolveLiveAutoDispatchAllowed(caps);
  const liveAutoDispatchBlockedByPolicy = caps !== null && !liveAutoDispatchAllowed;

  return (
    <SettingsGroup
      title="Voice Conversation (Turn-based & OpenAI Realtime)"
      testId="settings-group-voice-conversation"
    >
      <SettingsItem entry={VOICE_CONVERSATION_MODE_ENTRY}>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <SettingsEntryLabel entry={VOICE_CONVERSATION_MODE_ENTRY} />
          <Select
            disabled={disabled}
            value={prefs.conversation_mode}
            onValueChange={(value) => {
              void onPersistPrefs({
                conversation_mode: value === "live" ? "live" : "cascaded",
              });
            }}
          >
            <SelectTrigger
              {...settingsControlProps(VOICE_CONVERSATION_MODE_ENTRY)}
              className="w-60"
              data-testid="voice-conversation-mode-select"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="cascaded">Turn-based (STT → Agent → TTS)</SelectItem>
              <SelectItem value="live" disabled={!liveAvailable}>
                Live (OpenAI Realtime WebRTC)
                {!liveAvailable ? " (Unavailable)" : ""}
              </SelectItem>
            </SelectContent>
          </Select>
        </div>
        <p className="mt-2 text-xs text-muted-foreground">
          Open a session and click the waveform button beside the composer microphone to start a
          voice conversation attached to that agent.
        </p>
      </SettingsItem>

      <div className="mt-4 border-t border-border pt-4">
        <SettingsItem entry={VOICE_CONVERSATION_TURN_MODE_ENTRY}>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <SettingsEntryLabel entry={VOICE_CONVERSATION_TURN_MODE_ENTRY} />
            <Select
              disabled={disabled}
              value={prefs.conversation_turn_mode}
              onValueChange={(value) =>
                void onPersistPrefs({
                  conversation_turn_mode: value === "silence" ? "silence" : "manual",
                })
              }
            >
              <SelectTrigger
                {...settingsControlProps(VOICE_CONVERSATION_TURN_MODE_ENTRY)}
                className="w-60"
                data-testid="voice-conversation-turn-mode-select"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="manual">Manual confirm (Push-to-talk)</SelectItem>
                <SelectItem value="silence">Auto-send after silence pause</SelectItem>
              </SelectContent>
            </Select>
          </div>
        </SettingsItem>
      </div>

      <div className="mt-4 border-t border-border pt-4">
        <SettingsItem entry={VOICE_CONVERSATION_LIVE_DISPATCH_ENTRY}>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <SettingsEntryLabel entry={VOICE_CONVERSATION_LIVE_DISPATCH_ENTRY} />
            <Select
              disabled={disabled}
              value={liveAutoDispatchAllowed ? prefs.conversation_live_dispatch : "confirm"}
              onValueChange={(value) => {
                if (value === "auto" && !liveAutoDispatchAllowed) return;
                void onPersistPrefs({
                  conversation_live_dispatch: value === "auto" ? "auto" : "confirm",
                });
              }}
            >
              <SelectTrigger
                {...settingsControlProps(VOICE_CONVERSATION_LIVE_DISPATCH_ENTRY)}
                className="w-60"
                data-testid="voice-conversation-live-dispatch-select"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="confirm">Confirm before dispatch</SelectItem>
                <SelectItem value="auto" disabled={!liveAutoDispatchAllowed}>
                  Auto-dispatch turns
                  {liveAutoDispatchBlockedByPolicy ? " (Disabled by server policy)" : ""}
                </SelectItem>
              </SelectContent>
            </Select>
          </div>
          {liveAutoDispatchBlockedByPolicy && (
            <p
              className="mt-2 text-xs text-muted-foreground"
              data-testid="voice-live-dispatch-policy-notice"
            >
              Disabled by server policy. Live voice turns require explicit confirmation before
              dispatch.
            </p>
          )}
        </SettingsItem>
      </div>

      {liveProfiles.length > 0 && (
        <div className="mt-4 border-t border-border pt-4">
          <SettingsItem entry={VOICE_CONVERSATION_PROFILE_ENTRY}>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <SettingsEntryLabel entry={VOICE_CONVERSATION_PROFILE_ENTRY} />
              <Select
                disabled={disabled}
                value={
                  liveProfiles.some((profile) => profile.id === prefs.conversation_profile) ||
                  canCustomizeLive
                    ? prefs.conversation_profile
                    : ""
                }
                onValueChange={(value) => void onPersistPrefs({ conversation_profile: value })}
              >
                <SelectTrigger
                  {...settingsControlProps(VOICE_CONVERSATION_PROFILE_ENTRY)}
                  aria-label="Live conversation profile"
                  data-testid="voice-conversation-profile-select"
                  className="w-60"
                >
                  <SelectValue placeholder="Choose a profile" />
                </SelectTrigger>
                <SelectContent>
                  {liveProfiles.map((profile) => (
                    <SelectItem key={profile.id} value={profile.id}>
                      {profile.label}
                    </SelectItem>
                  ))}
                  {customCloudAllowed && <SelectItem value="custom">Custom</SelectItem>}
                </SelectContent>
              </Select>
            </div>
          </SettingsItem>
        </div>
      )}

      {canCustomizeLive &&
        liveDescriptor &&
        (liveDescriptor.models.length > 0 || liveDescriptor.allows_custom_models) && (
          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_CONVERSATION_MODEL_ENTRY}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <SettingsEntryLabel entry={VOICE_CONVERSATION_MODEL_ENTRY} />
                <PresetOrCustomSelect
                  disabled={disabled}
                  value={prefs.conversation_model ?? liveDescriptor.default_model ?? ""}
                  options={liveDescriptor.models.map((m) => ({ id: m, label: m }))}
                  allowsCustom={liveDescriptor.allows_custom_models === true}
                  placeholder="Enter realtime model ID"
                  customInputAriaLabel="Custom live conversation model ID"
                  selectTestId="voice-conversation-model-select"
                  customInputTestId="voice-conversation-model-custom-input"
                  controlProps={settingsControlProps(VOICE_CONVERSATION_MODEL_ENTRY)}
                  onCommit={(value) => void onPersistPrefs({ conversation_model: value })}
                />
              </div>
            </SettingsItem>
          </div>
        )}

      {canCustomizeLive &&
        liveDescriptor &&
        (liveDescriptor.voices.length > 0 || liveDescriptor.allows_custom_voices) && (
          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_CONVERSATION_VOICE_ENTRY}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <SettingsEntryLabel entry={VOICE_CONVERSATION_VOICE_ENTRY} />
                <PresetOrCustomSelect
                  disabled={disabled}
                  value={prefs.conversation_voice ?? liveDescriptor.default_voice ?? ""}
                  options={liveDescriptor.voices}
                  allowsCustom={liveDescriptor.allows_custom_voices === true}
                  placeholder="Enter realtime voice ID"
                  customInputAriaLabel="Custom live conversation voice ID"
                  selectTestId="voice-conversation-voice-select"
                  customInputTestId="voice-conversation-voice-custom-input"
                  controlProps={settingsControlProps(VOICE_CONVERSATION_VOICE_ENTRY)}
                  onCommit={(value) => void onPersistPrefs({ conversation_voice: value })}
                />
              </div>
            </SettingsItem>
          </div>
        )}

      {canCustomizeLive && liveDescriptor && (
        <div className="mt-4 border-t border-border pt-4">
          <SettingsItem entry={VOICE_CONVERSATION_INSTRUCTIONS_ENTRY}>
            <div className="flex flex-col gap-2">
              <SettingsEntryLabel entry={VOICE_CONVERSATION_INSTRUCTIONS_ENTRY} />
              <Textarea
                {...settingsControlProps(VOICE_CONVERSATION_INSTRUCTIONS_ENTRY)}
                disabled={disabled}
                rows={3}
                maxLength={MAX_CONVERSATION_INSTRUCTIONS_CHARS}
                placeholder="e.g. Keep updates to 1–2 sentences. Use British English and pronounce PR numbers plainly."
                value={instructionsDraft}
                onChange={(e) => setInstructionsDraft(e.target.value)}
                onBlur={commitInstructions}
                onKeyDown={(e) => {
                  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                    e.preventDefault();
                    commitInstructions();
                  }
                }}
                data-testid="voice-conversation-instructions-input"
              />
              <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                <span>
                  Appended as tone &amp; style guidance only; core tool and approval rules always
                  apply.
                </span>
                <span className="shrink-0 tabular-nums">
                  {instructionsDraft.length}/{MAX_CONVERSATION_INSTRUCTIONS_CHARS}
                </span>
              </div>
            </div>
          </SettingsItem>
        </div>
      )}
    </SettingsGroup>
  );
}
