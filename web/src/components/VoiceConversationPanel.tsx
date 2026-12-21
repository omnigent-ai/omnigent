"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { OctagonXIcon, PhoneOffIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { resumeReadAloud, stopReadAloud, useReadAloudState } from "@/lib/readAloud";
import {
  formatConversationFooterSummary,
  resolveEffectiveConversation,
  resolveEffectiveStt,
  useLiveVoiceCapabilities,
  useVoiceInputReady,
  useVoicePreferences,
  useVoiceScope,
  type VoiceConversationMode,
} from "@/lib/voicePreferences";
import { cn } from "@/lib/utils";
import { CascadedDraftEditor, CascadedVoiceControls } from "./voice/CascadedVoiceControls";
import { DelegationReceiptCard } from "./voice/DelegationReceiptCard";
import { LiveCaptionsList, LiveVoiceControls } from "./voice/LiveVoiceControls";
import { useCascadedVoiceTurn } from "./voice/useCascadedVoiceTurn";
import { useLiveVoiceSession } from "./voice/useLiveVoiceSession";

export interface VoiceConversationPanelProps {
  /** Authoritative Omnigent session this conversation is attached to. */
  sessionId: string;
  /** Human-readable session label shown in the panel header. */
  sessionLabel: string;
  /** Whether the attached coding agent is currently executing a turn. */
  isAgentRunning: boolean;
  sendDisabled?: boolean;
  onSendTurn: (text: string, sessionId: string, stableId: string) => string | void;
  /** Explicitly interrupts the running coding agent (never triggered implicitly). */
  onInterruptAgent?: () => void;
  /** Called right before the dock claims the microphone so composer dictation yields. */
  onBeforeMicStart?: () => void;
  /** Reports whether the voice dock currently owns the microphone. */
  onMicActiveChange?: (active: boolean) => void;
  /** Closes the voice panel without killing any running coding work. */
  onClose: () => void;
}

/**
 * Session-scoped Voice Conversation dock supporting:
 *
 * - **Turn-based (Cascaded):** STT → existing coding agent → TTS with
 *   editable draft, explicit turn confirmation (or optional pause commit),
 *   long-turn progress, and independent playback stop.
 * - **Live (OpenAI Realtime WebRTC + Sideband):** Full-duplex speech-to-speech
 *   with server-side delegation receipts, explicit dispatch confirmation, and
 *   barge-in/playback stop that never interrupts the coding agent.
 */
export function VoiceConversationPanel({
  sessionId,
  sessionLabel,
  isAgentRunning,
  sendDisabled = false,
  onSendTurn,
  onInterruptAgent,
  onBeforeMicStart,
  onMicActiveChange,
  onClose,
}: VoiceConversationPanelProps) {
  const serverInfo = useServerInfo();
  const voicePrefs = useVoicePreferences();
  const voiceScope = useVoiceScope();
  const readAloud = useReadAloudState();
  const voiceCaps = useLiveVoiceCapabilities();
  const inputReady = useVoiceInputReady() && serverInfo !== "loading";
  const [modeOverride, setMode] = useState<VoiceConversationMode | undefined>();
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const liveAudioRef = useRef<HTMLAudioElement | null>(null);

  const mode = modeOverride ?? voicePrefs.conversation_mode;
  const effectiveStt = resolveEffectiveStt(voicePrefs, voiceCaps);
  const serverDictationAvailable =
    serverInfo !== "loading" && serverInfo.dictation_available === true;
  const effectiveConv = resolveEffectiveConversation(
    voicePrefs,
    voiceCaps,
    mode,
    serverDictationAvailable,
  );
  const footerSummary = formatConversationFooterSummary(effectiveConv);

  const cascaded = useCascadedVoiceTurn({
    sessionId,
    voiceScope,
    mode,
    inputReady,
    isAgentRunning,
    sendDisabled,
    serverDictationAvailable,
    voicePrefs,
    effectiveStt,
    onSendTurn,
    onBeforeMicStart,
    onError: setErrorMessage,
  });

  const live = useLiveVoiceSession({
    sessionId,
    voiceScope,
    inputReady,
    voicePrefs,
    voiceCaps,
    audioRef: liveAudioRef,
    onBeforeMicStart,
    onError: setErrorMessage,
  });

  const handleEndConversation = useCallback(() => {
    cascaded.clearSilenceTimer();
    live.abortPendingConnect();
    cascaded.cancelTake();
    stopReadAloud();
    void live.stopLiveConnection();
    onClose();
  }, [cascaded, live, onClose]);

  useEffect(() => {
    return () => {
      stopReadAloud();
    };
  }, [sessionId, voiceScope]);

  const switchMode = useCallback(
    (nextMode: VoiceConversationMode) => {
      if (nextMode === mode) return;
      setErrorMessage(null);
      cascaded.resetForModeSwitch();
      live.abortPendingConnect();
      stopReadAloud();
      void live.stopLiveConnection();
      setMode(nextMode);
    },
    [cascaded, live, mode],
  );

  const micActive =
    cascaded.cascadedListening ||
    cascaded.cascadedConnecting ||
    live.liveState === "connecting" ||
    (live.liveState === "active" && !live.liveMuted);

  useEffect(() => {
    onMicActiveChange?.(micActive);
  }, [micActive, onMicActiveChange]);

  useEffect(() => {
    return () => {
      onMicActiveChange?.(false);
    };
  }, [onMicActiveChange]);

  return (
    <div
      data-testid="voice-conversation-panel"
      className="mb-1.5 rounded-xl border border-border/80 bg-card/95 px-2.5 py-2 shadow-xs"
    >
      <audio ref={liveAudioRef} autoPlay playsInline aria-hidden="true" className="sr-only" />

      {/* Compact single-row control bar */}
      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <div
            className="inline-flex items-center rounded-md border border-border bg-muted/40 p-0.5 text-[11px]"
            role="group"
            aria-label="Conversation mode"
          >
            <button
              type="button"
              aria-pressed={mode === "cascaded"}
              data-testid="voice-mode-cascaded"
              onClick={() => switchMode("cascaded")}
              className={cn(
                "rounded px-2 py-0.5 transition-colors",
                mode === "cascaded"
                  ? "bg-background font-medium text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              Turn-based
            </button>
            <button
              type="button"
              aria-pressed={mode === "live"}
              data-testid="voice-mode-live"
              onClick={() => switchMode("live")}
              className={cn(
                "rounded px-2 py-0.5 transition-colors",
                mode === "live"
                  ? "bg-background font-medium text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              Live
            </button>
          </div>

          {mode === "cascaded" && (
            <CascadedVoiceControls
              inputReady={inputReady}
              sendDisabled={sendDisabled}
              cascadedListening={cascaded.cascadedListening}
              cascadedConnecting={cascaded.cascadedConnecting}
              combinedDraft={cascaded.combinedDraft}
              queued={cascaded.queued}
              running={cascaded.running}
              agentElapsedS={cascaded.agentElapsedS}
              readAloud={readAloud}
              onToggleMic={() =>
                cascaded.cascadedListening
                  ? void cascaded.stopCascadedMic()
                  : void cascaded.startCascadedMic()
              }
              onSend={() => void cascaded.sendCascadedTurn()}
              onClear={cascaded.clearDraft}
              onResumeReadAloud={() => {
                if (readAloud.activeId) {
                  void resumeReadAloud(readAloud.activeId).then((result) => {
                    if (result.error) setErrorMessage(result.error);
                  });
                }
              }}
              onStopReadAloud={() => stopReadAloud()}
            />
          )}

          {mode === "live" && (
            <LiveVoiceControls
              inputReady={inputReady}
              liveState={live.liveState}
              liveMuted={live.liveMuted}
              liveAudioBlocked={live.liveAudioBlocked}
              sidebandConnected={live.sidebandConnected}
              liveAutoDispatchAllowed={live.liveAutoDispatchAllowed}
              liveAutoDispatch={live.liveAutoDispatch}
              liveAutoDispatchPending={live.liveAutoDispatchPending}
              onConnect={() => void live.startLiveConnection()}
              onToggleAutoDispatch={() => void live.toggleLiveAutoDispatch()}
              onToggleMute={live.toggleMute}
              onEnableAudio={live.resumeLiveAudio}
              onInterruptPlayback={live.interruptLivePlayback}
            />
          )}

          {isAgentRunning && onInterruptAgent && (
            <Button
              type="button"
              size="sm"
              variant="destructive"
              onClick={onInterruptAgent}
              data-testid="voice-interrupt-agent"
              className="h-7 px-2 text-xs"
            >
              <OctagonXIcon className="mr-1 size-3" />
              Interrupt agent
            </Button>
          )}
        </div>

        <Button
          type="button"
          size="sm"
          variant="ghost"
          onClick={handleEndConversation}
          data-testid="voice-end-conversation"
          aria-label="End conversation"
          className="h-7 px-2 text-xs text-muted-foreground hover:text-foreground"
        >
          <PhoneOffIcon className="mr-1 size-3.5" />
          End
        </Button>
      </div>

      {errorMessage && (
        <p
          role="alert"
          data-testid="voice-error-banner"
          className="mt-1.5 rounded-md bg-destructive/10 px-2 py-1 text-xs text-destructive"
        >
          {errorMessage}
        </p>
      )}

      {mode === "cascaded" && cascaded.showDraft && (
        <CascadedDraftEditor
          draftFinals={cascaded.draftFinals}
          draftInterim={cascaded.draftInterim}
          onChange={cascaded.handleDraftChange}
          onFocus={cascaded.handleDraftFocus}
          onBlur={cascaded.handleDraftBlur}
        />
      )}

      {mode === "live" && <LiveCaptionsList captions={live.liveCaptions} />}

      {mode === "live" && (
        <DelegationReceiptCard
          receipts={live.receipts}
          sessionLabel={sessionLabel}
          receiptBusyId={live.receiptBusyId}
          onConfirm={(id) => void live.handleConfirmReceipt(id)}
          onCancel={(id) => void live.handleCancelReceipt(id)}
        />
      )}

      {/* Subtle single-line provider & privacy footer */}
      <p
        className="mt-1.5 truncate text-[10.5px] text-muted-foreground/80"
        data-testid="voice-privacy-notice"
        title={`${footerSummary}. Ending or muting voice never stops running agent tasks.`}
      >
        {footerSummary} · Ending voice never stops agent tasks
      </p>
    </div>
  );
}
