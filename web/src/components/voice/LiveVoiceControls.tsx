"use client";

import { useEffect, useRef } from "react";
import {
  AudioLinesIcon,
  Loader2Icon,
  MicIcon,
  MicOffIcon,
  PlayIcon,
  VolumeXIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import type { VoiceLiveTranscriptEntry } from "@/lib/voiceLive";
import { cn } from "@/lib/utils";
import type { LiveConnectionPhase } from "./useLiveVoiceSession";

export interface LiveVoiceControlsProps {
  inputReady: boolean;
  liveState: LiveConnectionPhase;
  liveMuted: boolean;
  liveAudioBlocked: boolean;
  sidebandConnected: boolean;
  onConnect: () => void;
  onToggleMute: () => void;
  onEnableAudio: () => void;
  onInterruptPlayback: () => void;
}

export function LiveVoiceControls({
  inputReady,
  liveState,
  liveMuted,
  liveAudioBlocked,
  sidebandConnected,
  onConnect,
  onToggleMute,
  onEnableAudio,
  onInterruptPlayback,
}: LiveVoiceControlsProps) {
  return (
    <div className="flex flex-wrap items-center gap-1.5" data-testid="voice-live-body">
      {liveState !== "active" ? (
        <Button
          type="button"
          size="sm"
          disabled={liveState === "connecting" || !inputReady}
          onClick={onConnect}
          data-testid="voice-live-connect"
          className="h-7 px-2.5 text-xs"
        >
          {liveState === "connecting" ? (
            <Loader2Icon className="mr-1 size-3 animate-spin" />
          ) : (
            <AudioLinesIcon className="mr-1 size-3" />
          )}
          {liveState === "connecting" ? "Connecting…" : "Connect"}
        </Button>
      ) : (
        <>
          <Button
            type="button"
            size="sm"
            variant={liveMuted ? "secondary" : "default"}
            onClick={onToggleMute}
            data-testid="voice-live-mute"
            className="h-7 px-2.5 text-xs"
          >
            {liveMuted ? (
              <MicOffIcon className="mr-1 size-3" />
            ) : (
              <MicIcon className="mr-1 size-3" />
            )}
            {liveMuted ? "Unmute" : "Mute"}
          </Button>
          {liveAudioBlocked && (
            <Button
              type="button"
              size="sm"
              variant="default"
              onClick={onEnableAudio}
              data-testid="voice-live-enable-audio"
              className="h-7 px-2.5 text-xs"
            >
              <PlayIcon className="mr-1 size-3" />
              Enable audio
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            variant="ghost"
            onClick={onInterruptPlayback}
            data-testid="voice-live-stop-playback"
            className="h-7 px-2 text-xs text-muted-foreground hover:text-foreground"
          >
            <VolumeXIcon className="mr-1 size-3" />
            Stop playback
          </Button>
          <span className="inline-flex items-center gap-1 text-[11px] text-muted-foreground">
            <span
              className={cn(
                "size-1.5 rounded-full",
                liveMuted ? "bg-muted-foreground/50" : "bg-emerald-500",
              )}
            />
            {liveMuted ? "Muted" : sidebandConnected ? "Live" : "Connected"}
          </span>
        </>
      )}
    </div>
  );
}

export interface LiveCaptionsListProps {
  captions: readonly VoiceLiveTranscriptEntry[];
}

export function LiveCaptionsList({ captions }: LiveCaptionsListProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = containerRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [captions]);

  if (captions.length === 0) return null;

  return (
    <div
      ref={containerRef}
      role="log"
      aria-live="polite"
      aria-atomic="false"
      aria-label="Live voice captions"
      className="mt-1.5 max-h-24 space-y-0.5 overflow-y-auto rounded-lg border border-border/60 bg-muted/20 px-2.5 py-1.5 text-xs"
      data-testid="voice-live-captions"
    >
      {captions.map((entry) => (
        <p key={entry.entry_id} className="leading-snug">
          <span className="font-medium text-foreground">
            {entry.role === "user" ? "You: " : "Voice: "}
          </span>
          <span className={cn(!entry.final && "text-muted-foreground")}>{entry.text}</span>
        </p>
      ))}
    </div>
  );
}
