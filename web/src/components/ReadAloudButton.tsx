"use client";

import { useCallback, useEffect } from "react";
import { Loader2Icon, SquareIcon, Volume2Icon } from "lucide-react";
import { MessageAction } from "@/components/ai-elements/message";
import { showToast } from "@/components/ui/toast";
import {
  resumeReadAloud,
  startReadAloud,
  stopReadAloud,
  supportsBrowserSpeechSynthesis,
  useReadAloudState,
} from "@/lib/readAloud";
import {
  resolveEffectiveTts,
  useLiveVoiceCapabilities,
  useVoicePreferences,
  useVoiceScope,
} from "@/lib/voicePreferences";

export interface ReadAloudButtonProps {
  /** Stable identifier for this assistant reply (used to coordinate active playback). */
  messageId: string;
  /** Completed assistant markdown text; sanitized for speech without altering stored text. */
  text: string;
}

/**
 * Play/stop read-aloud control on completed assistant replies.
 *
 * Uses the user's configured TTS provider (Browser Speech Synthesis by default,
 * or opt-in OpenAI / ElevenLabs streaming TTS). Stopping immediately silences
 * playback and never affects or interrupts any running agent turn.
 */
export function ReadAloudButton({ messageId, text }: ReadAloudButtonProps) {
  const voicePrefs = useVoicePreferences();
  const readAloud = useReadAloudState();
  const voiceCaps = useLiveVoiceCapabilities();
  const voiceScope = useVoiceScope();
  useEffect(() => () => stopReadAloud(messageId), [messageId, voiceScope]);
  const selection = resolveEffectiveTts(voicePrefs, voiceCaps);

  const isActive = readAloud.activeId === messageId;
  const isLoading = isActive && readAloud.phase === "loading";
  const isReady = isActive && readAloud.phase === "ready";
  const isPlaying = isActive && readAloud.phase === "playing";

  const canRender =
    text.trim().length > 0 &&
    (selection.provider !== "browser" || supportsBrowserSpeechSynthesis());

  const handleClick = useCallback(async () => {
    if (isActive && !isReady) {
      stopReadAloud();
      return;
    }
    const result = isReady
      ? await resumeReadAloud(messageId)
      : await startReadAloud(messageId, text, voiceScope);
    if (!result.ok && result.error) {
      showToast(result.error);
    }
  }, [isActive, isReady, messageId, text, voiceScope]);

  if (!canRender) return null;

  const tooltip = isLoading
    ? "Stop loading speech"
    : isPlaying
      ? "Stop reading aloud"
      : isReady
        ? "Play prepared audio"
        : `Read aloud (${selection.label})`;

  return (
    <MessageAction
      tooltip={tooltip}
      label={tooltip}
      size="icon-xxs"
      className="[@media(pointer:coarse)]:size-8"
      aria-pressed={isPlaying || isLoading}
      data-testid="read-aloud-message"
      data-read-aloud-state={isActive ? readAloud.phase : "idle"}
      onClick={() => void handleClick()}
      componentId="chat.message.read_aloud"
    >
      {isLoading ? (
        <Loader2Icon size={14} className="animate-spin" />
      ) : isPlaying ? (
        <SquareIcon size={12} className="fill-current" />
      ) : (
        <Volume2Icon size={14} />
      )}
    </MessageAction>
  );
}
