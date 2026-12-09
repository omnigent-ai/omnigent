"use client";

import {
  Loader2Icon,
  MicIcon,
  MicOffIcon,
  PlayIcon,
  SendIcon,
  Trash2Icon,
  VolumeXIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import type { ReadAloudState } from "@/lib/readAloud";

export interface CascadedVoiceControlsProps {
  inputReady: boolean;
  sendDisabled: boolean;
  cascadedListening: boolean;
  cascadedConnecting: boolean;
  combinedDraft: string;
  queued: boolean;
  running: boolean;
  agentElapsedS: number;
  readAloud: ReadAloudState;
  onToggleMic: () => void;
  onSend: () => void;
  onClear: () => void;
  onResumeReadAloud: () => void;
  onStopReadAloud: () => void;
}

export function CascadedVoiceControls({
  inputReady,
  sendDisabled,
  cascadedListening,
  cascadedConnecting,
  combinedDraft,
  queued,
  running,
  agentElapsedS,
  readAloud,
  onToggleMic,
  onSend,
  onClear,
  onResumeReadAloud,
  onStopReadAloud,
}: CascadedVoiceControlsProps) {
  const isPlayingTts = readAloud.phase !== "idle";

  return (
    <div className="flex flex-wrap items-center gap-1.5" data-testid="voice-cascaded-body">
      <Button
        type="button"
        size="sm"
        variant={cascadedListening ? "secondary" : "default"}
        disabled={cascadedConnecting || !inputReady}
        onClick={onToggleMic}
        data-testid="voice-cascaded-mic-toggle"
        className="h-7 px-2.5 text-xs"
      >
        {cascadedConnecting ? (
          <Loader2Icon className="mr-1 size-3 animate-spin" />
        ) : cascadedListening ? (
          <MicOffIcon className="mr-1 size-3" />
        ) : (
          <MicIcon className="mr-1 size-3" />
        )}
        {cascadedListening ? "Stop" : "Speak"}
      </Button>

      {(combinedDraft || cascadedListening) && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={!combinedDraft || sendDisabled || cascadedConnecting}
          onClick={onSend}
          data-testid="voice-cascaded-send"
          className="h-7 px-2.5 text-xs"
        >
          <SendIcon className="mr-1 size-3" />
          Send
        </Button>
      )}

      {combinedDraft && (
        <Button
          type="button"
          size="sm"
          variant="ghost"
          onClick={onClear}
          data-testid="voice-cascaded-clear"
          className="h-7 px-2 text-xs text-muted-foreground"
        >
          <Trash2Icon className="size-3" />
          <span className="sr-only">Clear</span>
        </Button>
      )}

      {readAloud.phase === "ready" && readAloud.activeId && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={onResumeReadAloud}
          className="h-7 px-2 text-xs"
        >
          <PlayIcon className="mr-1 size-3" />
          Play reply
        </Button>
      )}

      {isPlayingTts && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={onStopReadAloud}
          data-testid="voice-stop-playback"
          className="h-7 px-2 text-xs"
        >
          <VolumeXIcon className="mr-1 size-3" />
          Stop playback
        </Button>
      )}

      {queued && <span className="text-[11px] text-muted-foreground">Queued</span>}
      {running && (
        <span className="inline-flex items-center gap-1 text-[11px] text-muted-foreground">
          <Loader2Icon className="size-3 animate-spin" />
          Working ({agentElapsedS}s)
        </span>
      )}
      {cascadedListening && !combinedDraft && !running && (
        <span className="text-[11px] text-muted-foreground">Listening…</span>
      )}
    </div>
  );
}

export interface CascadedDraftEditorProps {
  draftFinals: string;
  draftInterim: string;
  onChange: (value: string) => void;
  onFocus: () => void;
  onBlur: () => void;
}

export function CascadedDraftEditor({
  draftFinals,
  draftInterim,
  onChange,
  onFocus,
  onBlur,
}: CascadedDraftEditorProps) {
  return (
    <div className="mt-1.5 rounded-lg border border-border/60 bg-muted/20 px-2.5 py-1.5 text-xs">
      <textarea
        aria-label="Spoken turn draft"
        data-testid="voice-cascaded-draft"
        rows={2}
        value={draftFinals}
        onChange={(e) => onChange(e.target.value)}
        onFocus={onFocus}
        onBlur={onBlur}
        className="w-full resize-y bg-transparent text-xs text-foreground outline-none"
      />
      {draftInterim && (
        <p className="text-muted-foreground" data-testid="voice-cascaded-interim">
          {draftInterim}
        </p>
      )}
    </div>
  );
}
