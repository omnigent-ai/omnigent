"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { collectBubbleMarkdown } from "@/components/chat/chatBubbleParts";
import { DictationSession } from "@/lib/dictation";
import { randomUUID } from "@/lib/randomUUID";
import { startReadAloud, stopReadAloud } from "@/lib/readAloud";
import { buildBubbles } from "@/lib/renderItems";
import {
  buildDictationStartOptions,
  type EffectiveSttSelection,
  type VoiceConversationMode,
  type VoicePreferences,
} from "@/lib/voicePreferences";
import { useChatStore } from "@/store/chatStore";

interface DictationTake {
  stop: () => Promise<void>;
  cancel: () => void;
  stopping?: Promise<void>;
}

interface SpeechRecognitionLike {
  continuous: boolean;
  interimResults: boolean;
  lang: string;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: { error?: string }) => void) | null;
  onend: (() => void) | null;
  onspeechstart: (() => void) | null;
  start: () => void;
  stop: () => void;
  abort: () => void;
}

interface SpeechRecognitionEventLike {
  resultIndex: number;
  results: ArrayLike<{
    isFinal: boolean;
    0: { transcript: string };
  }>;
}

function createBrowserSpeechRecognition(): SpeechRecognitionLike | null {
  if (typeof window === "undefined") return null;
  const win = window as unknown as {
    SpeechRecognition?: new () => SpeechRecognitionLike;
    webkitSpeechRecognition?: new () => SpeechRecognitionLike;
  };
  const Ctor = win.SpeechRecognition ?? win.webkitSpeechRecognition;
  if (!Ctor) return null;
  try {
    return new Ctor();
  } catch {
    return null;
  }
}

const SILENCE_COMMIT_MS = 2_400;
const MAX_BROWSER_STT_RESTARTS = 12;

function isDirectShellCommandInput(text: string): boolean {
  const trimmed = text.trimStart();
  return trimmed.startsWith("!") && trimmed.slice(1).trim().length > 0;
}

export interface UseCascadedVoiceTurnOptions {
  sessionId: string;
  voiceScope: string;
  mode: VoiceConversationMode;
  inputReady: boolean;
  isAgentRunning: boolean;
  sendDisabled: boolean;
  serverDictationAvailable: boolean;
  voicePrefs: VoicePreferences;
  effectiveStt: EffectiveSttSelection;
  onSendTurn: (text: string, sessionId: string, stableId: string) => string | void;
  onBeforeMicStart?: () => void;
  onError: (message: string | null) => void;
}

export function useCascadedVoiceTurn({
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
  onError,
}: UseCascadedVoiceTurnOptions) {
  const [cascadedListening, setCascadedListening] = useState(false);
  const [cascadedConnecting, setCascadedConnecting] = useState(false);
  const [draftFinals, renderFinals] = useState("");
  const [draftInterim, renderInterim] = useState("");
  const [draftEditing, setDraftEditing] = useState(false);
  const [agentElapsedS, setAgentElapsedS] = useState(0);
  const [submittedId, setSubmittedId] = useState<string | null>(null);

  const queued = useChatStore(
    (s) =>
      submittedId !== null &&
      s.queuedMessages.some((m) => m.conversationId === sessionId && m.stableId === submittedId),
  );
  const voiceResponse = useChatStore((s) =>
    submittedId && s.conversationId === sessionId && s.activeResponse?.inputStableId === submittedId
      ? s.activeResponse
      : null,
  );
  const blocksLength = useChatStore((s) => (submittedId ? s.blocks.length : 0));
  const running = voiceResponse?.state === "streaming" && isAgentRunning;

  const takeRef = useRef<DictationTake | null>(null);
  const generation = useRef(0);
  const sendingRef = useRef(false);
  const silenceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const draftFinalsRef = useRef("");
  const draftInterimRef = useRef("");
  const sendRef = useRef({ onSendTurn, sessionId, sendDisabled });
  sendRef.current = { onSendTurn, sessionId, sendDisabled };

  const setDraftFinals = useCallback((text: string) => {
    draftFinalsRef.current = text;
    renderFinals(text);
  }, []);
  const setDraftInterim = useCallback((text: string) => {
    draftInterimRef.current = text;
    renderInterim(text);
  }, []);
  const appendFinal = useCallback(
    (text: string) => {
      if (text.trim())
        setDraftFinals([draftFinalsRef.current, text.trim()].filter(Boolean).join(" "));
      setDraftInterim("");
    },
    [setDraftFinals, setDraftInterim],
  );

  const clearSilenceTimer = useCallback(() => {
    if (silenceTimerRef.current !== null) {
      clearTimeout(silenceTimerRef.current);
      silenceTimerRef.current = null;
    }
  }, []);

  const cancelTake = useCallback(() => {
    generation.current += 1;
    clearSilenceTimer();
    const take = takeRef.current;
    takeRef.current = null;
    take?.cancel();
    setCascadedConnecting(false);
    setCascadedListening(false);
  }, [clearSilenceTimer]);

  const stopCascadedMic = useCallback(async () => {
    clearSilenceTimer();
    const take = takeRef.current;
    if (!take) return true;
    try {
      take.stopping ??= Promise.resolve().then(take.stop);
      await take.stopping;
      return true;
    } catch (error) {
      if (takeRef.current === take) {
        onError(error instanceof Error ? error.message : "Dictation failed.");
      }
      return false;
    } finally {
      if (takeRef.current === take) {
        takeRef.current = null;
        setCascadedListening(false);
      }
    }
  }, [clearSilenceTimer, onError]);

  const sendCascadedTurn = useCallback(async () => {
    if (sendingRef.current || sendRef.current.sendDisabled) return;
    sendingRef.current = true;
    const version = generation.current;
    const target = sendRef.current.sessionId;
    try {
      if (!(await stopCascadedMic())) return;
      const current = sendRef.current;
      if (generation.current !== version || target !== current.sessionId || current.sendDisabled)
        return;
      const text = [draftFinalsRef.current, draftInterimRef.current]
        .filter(Boolean)
        .join(" ")
        .trim();
      if (!text) return;
      if (isDirectShellCommandInput(text)) {
        onError("Direct shell input is unavailable through voice.");
        return;
      }
      const id = current.onSendTurn(text, target, randomUUID().replace(/-/g, ""));
      if (!id) {
        onError(
          "Could not send voice turn right now. Check that this session is ready and try again.",
        );
        return;
      }
      onError(null);
      setDraftFinals("");
      setDraftInterim("");
      setDraftEditing(false);
      setSubmittedId(id);
      setAgentElapsedS(0);
      stopReadAloud();
    } finally {
      sendingRef.current = false;
    }
  }, [onError, setDraftFinals, setDraftInterim, stopCascadedMic]);

  const scheduleSilenceCommit = useCallback(() => {
    clearSilenceTimer();
    if (voicePrefs.conversation_turn_mode !== "silence" || takeRef.current?.stopping) return;
    silenceTimerRef.current = setTimeout(() => void sendCascadedTurn(), SILENCE_COMMIT_MS);
  }, [clearSilenceTimer, sendCascadedTurn, voicePrefs.conversation_turn_mode]);

  const startCascadedMic = useCallback(async () => {
    if (!inputReady || takeRef.current || sendingRef.current) return;
    onError(null);
    if (effectiveStt.blockedReason) {
      onError(effectiveStt.blockedReason);
      return;
    }
    onBeforeMicStart?.();
    stopReadAloud();
    clearSilenceTimer();
    const version = ++generation.current;
    const controller = new AbortController();
    let session: DictationSession | undefined;
    const take: DictationTake = {
      stop: async () => {
        if (!session) throw new Error("Microphone is still connecting.");
        const tail = await session.stop();
        if (takeRef.current === take) appendFinal(tail || draftInterimRef.current);
      },
      cancel: () => {
        controller.abort();
        session?.cancel();
      },
    };
    takeRef.current = take;
    const finish = () => {
      if (takeRef.current !== take) return;
      takeRef.current = null;
      setCascadedListening(false);
      setCascadedConnecting(false);
    };
    const failed = (message: string) => {
      if (takeRef.current !== take) return;
      generation.current += 1;
      clearSilenceTimer();
      finish();
      onError(message);
    };
    const onFinal = (text: string) => {
      if (takeRef.current !== take) return;
      appendFinal(text);
      if (text.trim() && !take.stopping) scheduleSilenceCommit();
    };
    const onPartial = (text: string) => {
      if (takeRef.current !== take) return;
      clearSilenceTimer();
      setDraftInterim(text);
    };
    const useBrowser =
      effectiveStt.provider === "browser" ||
      (effectiveStt.provider === "auto" && !serverDictationAvailable);
    if (useBrowser) {
      const rec = createBrowserSpeechRecognition();
      if (!rec) {
        failed(
          "Browser speech recognition is unavailable. Choose a dictation provider in Settings → Voice.",
        );
        return;
      }
      rec.continuous = true;
      rec.interimResults = true;
      if (effectiveStt.language) rec.lang = effectiveStt.language;
      let stopped: (() => void) | undefined;
      let manualStop = false;
      let emptyRestarts = 0;
      take.stop = () =>
        new Promise<void>((resolve) => {
          manualStop = true;
          stopped = resolve;
          try {
            rec.stop();
          } catch {
            finish();
            resolve();
          }
        });
      take.cancel = () => {
        manualStop = true;
        try {
          rec.abort();
        } catch {
          // Already stopped.
        }
        stopped?.();
      };
      rec.onspeechstart = () => {
        if (takeRef.current === take) clearSilenceTimer();
      };
      rec.onresult = (event) => {
        if (takeRef.current !== take) return;
        emptyRestarts = 0;
        let interim = "";
        for (let i = event.resultIndex; i < event.results.length; i++) {
          const result = event.results[i];
          if (result.isFinal) onFinal(result[0].transcript);
          else interim += result[0].transcript;
        }
        if (interim) onPartial(interim);
      };
      rec.onerror = (event) => {
        // Safari fires "no-speech" right before onend during a natural pause; let onend restart.
        if (event.error === "no-speech" && !manualStop && takeRef.current === take) return;
        manualStop = true;
        failed(`Browser speech recognition failed (${event.error ?? "unknown"}).`);
        stopped?.();
      };
      rec.onend = () => {
        if (takeRef.current !== take) {
          stopped?.();
          return;
        }
        if (draftInterimRef.current) onFinal(draftInterimRef.current);
        if (!manualStop && !take.stopping && emptyRestarts < MAX_BROWSER_STT_RESTARTS) {
          emptyRestarts += 1;
          try {
            rec.start();
            return;
          } catch {
            // Fall through to clean stop if browser rejects restart.
          }
        }
        finish();
        stopped?.();
      };
      try {
        rec.start();
        setCascadedListening(true);
      } catch (error) {
        failed(error instanceof Error ? error.message : "Could not start browser microphone.");
      }
      return;
    }

    setCascadedConnecting(true);
    const options = buildDictationStartOptions(voicePrefs, effectiveStt);
    try {
      session = await DictationSession.start(
        { onPartial, onFinal, onError: failed },
        controller.signal,
        options,
      );
      if (generation.current !== version || takeRef.current !== take) {
        session.cancel();
        return;
      }
      setCascadedListening(true);
    } catch (error) {
      failed(error instanceof Error ? error.message : "Could not start microphone.");
    } finally {
      if (generation.current === version) setCascadedConnecting(false);
    }
  }, [
    appendFinal,
    clearSilenceTimer,
    effectiveStt,
    inputReady,
    onBeforeMicStart,
    onError,
    scheduleSilenceCommit,
    serverDictationAvailable,
    setDraftInterim,
    voicePrefs,
  ]);

  const handleDraftChange = useCallback(
    (nextText: string) => {
      clearSilenceTimer();
      setDraftEditing(true);
      setDraftFinals(nextText);
    },
    [clearSilenceTimer, setDraftFinals],
  );

  const handleDraftFocus = useCallback(() => {
    setDraftEditing(true);
  }, []);

  const handleDraftBlur = useCallback(() => {
    if (!draftFinalsRef.current.trim() && !draftInterimRef.current.trim()) {
      setDraftEditing(false);
    }
  }, []);

  const clearDraft = useCallback(() => {
    clearSilenceTimer();
    setDraftFinals("");
    setDraftInterim("");
    setDraftEditing(false);
  }, [clearSilenceTimer, setDraftFinals, setDraftInterim]);

  const resetForModeSwitch = useCallback(() => {
    clearSilenceTimer();
    cancelTake();
    setSubmittedId(null);
    setDraftEditing(false);
  }, [cancelTake, clearSilenceTimer]);

  useEffect(() => {
    if (!running) return;
    const began = Date.now();
    const timer = setInterval(
      () => setAgentElapsedS(Math.floor((Date.now() - began) / 1000)),
      1000,
    );
    return () => clearInterval(timer);
  }, [running, submittedId]);

  useEffect(() => {
    if (mode !== "cascaded" || !voiceResponse || voiceResponse.state === "streaming") return;
    const state = useChatStore.getState();
    const id = voiceResponse.responseId;
    if (
      state.conversationId !== sessionId ||
      voiceResponse.state !== "completed" ||
      (id && state.interruptedResponseIds.includes(id))
    ) {
      setSubmittedId(null);
      return;
    }
    if (!id) return;
    const bubbles = buildBubbles(
      state.blocks,
      state.activeResponse,
      undefined,
      state.interruptedResponseIds,
    );
    for (let i = bubbles.length - 1; i >= 0; i--) {
      const bubble = bubbles[i];
      if (bubble.kind !== "assistant" || bubble.responseId !== id) continue;
      const text = collectBubbleMarkdown(bubble.items);
      if (!text) continue;
      setSubmittedId(null);
      void startReadAloud(`${sessionId}:${bubble.stableId}`, text, voiceScope).then((result) => {
        if (result.error) onError(result.error);
      });
      return;
    }
  }, [voiceResponse, blocksLength, mode, onError, sessionId, voiceScope]);

  useEffect(() => {
    return () => {
      clearSilenceTimer();
      cancelTake();
    };
  }, [cancelTake, clearSilenceTimer, sessionId, voiceScope]);

  const combinedDraft = [draftFinals, draftInterim].filter(Boolean).join(" ").trim();
  const showDraft = Boolean(combinedDraft) || draftEditing;

  return {
    cascadedListening,
    cascadedConnecting,
    draftFinals,
    draftInterim,
    combinedDraft,
    showDraft,
    queued,
    running,
    agentElapsedS,
    startCascadedMic,
    stopCascadedMic,
    sendCascadedTurn,
    handleDraftChange,
    handleDraftFocus,
    handleDraftBlur,
    clearDraft,
    cancelTake,
    clearSilenceTimer,
    resetForModeSwitch,
  };
}
