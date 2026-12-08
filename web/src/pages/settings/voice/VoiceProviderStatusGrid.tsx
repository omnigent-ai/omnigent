"use client";

import { CheckCircle2Icon, CloudIcon, MicIcon } from "lucide-react";
import { SettingsGroup } from "@/components/SettingsGroup";
import { SettingsLabel } from "@/components/SettingsLabel";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { VoiceProfileCapability, VoiceProviderCapability } from "@/lib/capabilities";
import { findProvider, unavailableReasonText } from "@/lib/voicePreferences";
import { cn } from "@/lib/utils";
import { VoiceCredentialCard } from "./VoiceCredentialCard";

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

export interface VoiceProviderStatusGridProps {
  sttProviders: readonly VoiceProviderCapability[];
  ttsProviders: readonly VoiceProviderCapability[];
  conversationProviders?: readonly VoiceProviderCapability[];
  profiles: readonly VoiceProfileCapability[];
  selectedProfile: string | undefined;
  voiceEnabled: boolean;
  cloudPolicyAllows: boolean;
  editingKeyProvider: string | null;
  apiKeyDraft: string;
  keyBusyProvider: string | null;
  onStartEditKey: (providerId: string) => void;
  onCancelEditKey: () => void;
  onApiKeyDraftChange: (next: string) => void;
  onSaveApiKey: (providerId: string) => void;
  onRemoveApiKey: (providerId: string) => void;
  onApplyProfile: (profile: VoiceProfileCapability) => void;
}

const EMPTY_PROVIDERS: readonly VoiceProviderCapability[] = [];

export function VoiceProviderStatusGrid({
  sttProviders,
  ttsProviders,
  conversationProviders = EMPTY_PROVIDERS,
  profiles,
  selectedProfile,
  voiceEnabled,
  cloudPolicyAllows,
  editingKeyProvider,
  apiKeyDraft,
  keyBusyProvider,
  onStartEditKey,
  onCancelEditKey,
  onApiKeyDraftChange,
  onSaveApiKey,
  onRemoveApiKey,
  onApplyProfile,
}: VoiceProviderStatusGridProps) {
  const liveConversationProviders = conversationProviders.filter((p) => p.id !== "cascaded");
  const providerIds = Array.from(
    new Set(
      [...sttProviders, ...ttsProviders, ...liveConversationProviders].map(
        (provider) => provider.id,
      ),
    ),
  );

  return (
    <SettingsGroup title="Server providers" testId="settings-group-voice-status">
      <div className="grid gap-2.5 sm:grid-cols-2" data-testid="voice-provider-status-grid">
        {providerIds.map((pid) => {
          const dictation = findProvider(sttProviders, pid);
          const synthesis = findProvider(ttsProviders, pid);
          const conversation = findProvider(liveConversationProviders, pid);
          const candidates = [dictation, synthesis, conversation].filter(
            (entry): entry is VoiceProviderCapability => entry !== undefined,
          );
          const item = candidates.find((entry) => entry.available) ?? candidates[0];
          if (!item) return null;
          const ready = item.available;
          const roles: string[] = [];
          const partialRoleReasons: string[] = [];
          if (dictation) {
            const roleUnavailable = ready && !dictation.available;
            roles.push(
              `Dictation · ${dictation.data_destination}${roleUnavailable ? " (Unavailable)" : ""}`,
            );
            if (roleUnavailable) {
              partialRoleReasons.push(
                `Dictation unavailable: ${unavailableReasonText(dictation.unavailable_reason, pid)}`,
              );
            }
          }
          if (synthesis) {
            const roleUnavailable = ready && !synthesis.available;
            roles.push(
              `Read aloud · ${synthesis.data_destination}${roleUnavailable ? " (Unavailable)" : ""}`,
            );
            if (roleUnavailable) {
              partialRoleReasons.push(
                `Read aloud unavailable: ${unavailableReasonText(synthesis.unavailable_reason, pid)}`,
              );
            }
          }
          if (conversation) {
            const roleUnavailable = ready && !conversation.available;
            roles.push(
              `Live conversation · ${conversation.data_destination}${roleUnavailable ? " (Unavailable)" : ""}`,
            );
            if (roleUnavailable) {
              partialRoleReasons.push(
                `Live conversation unavailable: ${unavailableReasonText(conversation.unavailable_reason, pid)}`,
              );
            }
          }
          const canManageCardCredentials =
            Boolean(dictation || synthesis) && item.external_data && item.can_manage_credentials;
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
                  {item.label || pid}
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
              {partialRoleReasons.map((reason) => (
                <p key={reason} className="text-xs text-muted-foreground">
                  {reason}
                </p>
              ))}
              {canManageCardCredentials && (
                <VoiceCredentialCard
                  provider={item}
                  ready={ready}
                  voiceEnabled={voiceEnabled}
                  cloudPolicyAllows={cloudPolicyAllows}
                  editing={editingKeyProvider === pid}
                  draft={apiKeyDraft}
                  busy={keyBusyProvider === pid}
                  onStartEdit={() => onStartEditKey(pid)}
                  onCancelEdit={onCancelEditKey}
                  onDraftChange={onApiKeyDraftChange}
                  onSave={() => onSaveApiKey(pid)}
                  onRemove={() => onRemoveApiKey(pid)}
                />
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
              if (chosen) onApplyProfile(chosen);
            }}
          >
            <SelectTrigger
              aria-label="Server voice profile"
              className="w-56"
              data-testid="voice-profile-select"
            >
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
  );
}
