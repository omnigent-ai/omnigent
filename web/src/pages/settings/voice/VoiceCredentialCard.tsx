"use client";

import { KeyRoundIcon, Trash2Icon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { VoiceProviderCapability } from "@/lib/capabilities";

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

const DEFAULT_CREDENTIAL_HINT = {
  placeholder: "Paste API key",
  note: "Stored write-only in the server secret store.",
};

export interface VoiceCredentialCardProps {
  provider: VoiceProviderCapability;
  ready: boolean;
  voiceEnabled: boolean;
  cloudPolicyAllows: boolean;
  editing: boolean;
  draft: string;
  busy: boolean;
  onStartEdit: () => void;
  onCancelEdit: () => void;
  onDraftChange: (next: string) => void;
  onSave: () => void;
  onRemove: () => void;
}

export function VoiceCredentialCard({
  provider,
  ready,
  voiceEnabled,
  cloudPolicyAllows,
  editing,
  draft,
  busy,
  onStartEdit,
  onCancelEdit,
  onDraftChange,
  onSave,
  onRemove,
}: VoiceCredentialCardProps) {
  const pid = provider.id;
  const label = provider.label || pid;
  const hint = CREDENTIAL_HINTS[pid] ?? DEFAULT_CREDENTIAL_HINT;

  return (
    <div className="mt-1.5 border-t border-border/60 pt-2">
      {editing && voiceEnabled && cloudPolicyAllows && provider.credential_source !== "config" ? (
        <div className="flex flex-col gap-2">
          <Input
            type="password"
            autoComplete="off"
            spellCheck={false}
            aria-label={`${label} API key`}
            placeholder={hint.placeholder}
            value={draft}
            onChange={(e) => onDraftChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") onSave();
              if (e.key === "Escape") onCancelEdit();
            }}
            disabled={busy}
            data-testid={`voice-api-key-input-${pid}`}
          />
          <p className="text-[11px] text-muted-foreground">{hint.note}</p>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              size="sm"
              disabled={busy || draft.trim().length < 8}
              onClick={onSave}
              data-testid={`voice-api-key-save-${pid}`}
            >
              {busy ? "Saving…" : "Save key"}
            </Button>
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={onCancelEdit}>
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
              !voiceEnabled || !cloudPolicyAllows || busy || provider.credential_source === "config"
            }
            onClick={onStartEdit}
            data-testid={`voice-api-key-configure-${pid}`}
          >
            <KeyRoundIcon className="mr-1.5 size-3.5" />
            {ready ? "Replace API key" : "Configure API key"}
          </Button>
          {provider.has_stored_credential && (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={busy}
              onClick={onRemove}
              data-testid={`voice-api-key-remove-${pid}`}
            >
              <Trash2Icon className="mr-1 size-3.5" />
              Remove saved key
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
