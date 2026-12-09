"use client";

import { type RefObject, useCallback, useEffect, useRef, useState } from "react";
import { showToast } from "@/components/ui/toast";
import type { VoiceCapabilities } from "@/lib/capabilities";
import { stopReadAloud } from "@/lib/readAloud";
import {
  isStaleVoiceSessionError,
  VoiceLiveClient,
  VoiceLiveHttpError,
  type StartVoiceLiveOptions,
  type VoiceDelegationReceipt,
  type VoiceLiveTranscriptEntry,
} from "@/lib/voiceLive";
import {
  resolveEffectiveConversation,
  resolveLiveAutoDispatchAllowed,
  type VoicePreferences,
} from "@/lib/voicePreferences";

export type LiveConnectionPhase = "idle" | "connecting" | "active" | "error";

export interface UseLiveVoiceSessionOptions {
  sessionId: string;
  voiceScope: string;
  inputReady: boolean;
  voicePrefs: VoicePreferences;
  voiceCaps: VoiceCapabilities | null;
  audioRef: RefObject<HTMLAudioElement | null>;
  onBeforeMicStart?: () => void;
  onError: (message: string | null) => void;
}

export function useLiveVoiceSession({
  sessionId,
  voiceScope,
  inputReady,
  voicePrefs,
  voiceCaps,
  audioRef,
  onBeforeMicStart,
  onError,
}: UseLiveVoiceSessionOptions) {
  const [liveState, setLiveState] = useState<LiveConnectionPhase>("idle");
  const [liveMuted, setLiveMuted] = useState(false);
  const [liveAudioBlocked, setLiveAudioBlocked] = useState(false);
  const [sidebandConnected, setSidebandConnected] = useState(false);
  const [liveCaptions, setLiveCaptions] = useState<VoiceLiveTranscriptEntry[]>([]);
  const [receipts, setReceipts] = useState<VoiceDelegationReceipt[]>([]);
  const [receiptBusyId, setReceiptBusyId] = useState<string | null>(null);
  const [autoDispatchOverride, setAutoDispatchOverride] = useState<{
    scopeKey: string;
    value: boolean;
  } | null>(null);
  const [liveAutoDispatchPending, setLiveAutoDispatchPending] = useState(false);

  const sessionScopeKey = `${sessionId}\0${voiceScope}`;
  const liveAutoDispatchAllowed = resolveLiveAutoDispatchAllowed(voiceCaps);
  const defaultAutoDispatch =
    liveAutoDispatchAllowed && voicePrefs.conversation_live_dispatch === "auto";
  const scopedAutoDispatchOverride =
    autoDispatchOverride?.scopeKey === sessionScopeKey ? autoDispatchOverride.value : null;
  const liveAutoDispatch = liveAutoDispatchAllowed
    ? (scopedAutoDispatchOverride ?? defaultAutoDispatch)
    : false;

  const liveClientRef = useRef<VoiceLiveClient | null>(null);
  const connectAbortRef = useRef<AbortController | null>(null);

  const abortPendingConnect = useCallback(() => {
    connectAbortRef.current?.abort();
    connectAbortRef.current = null;
  }, []);

  const dismissPendingReceipts = useCallback(() => {
    setReceipts((prev) =>
      prev.some((r) => r.status === "pending_confirmation")
        ? prev.filter((r) => r.status !== "pending_confirmation")
        : prev,
    );
  }, []);

  const dismissPendingReceipt = useCallback((receiptId: string) => {
    setReceipts((prev) =>
      prev.map((r) =>
        r.receipt_id === receiptId && r.status === "pending_confirmation"
          ? { ...r, status: "cancelled", summary: "Cancelled locally." }
          : r,
      ),
    );
  }, []);

  const stopLiveConnection = useCallback(async () => {
    abortPendingConnect();
    const client = liveClientRef.current;
    liveClientRef.current = null;
    if (client) {
      await client.close();
    }
    setLiveState("idle");
    setLiveMuted(false);
    setLiveAudioBlocked(false);
    setSidebandConnected(false);
    dismissPendingReceipts();
  }, [abortPendingConnect, dismissPendingReceipts]);

  const startLiveConnection = useCallback(async () => {
    if (!inputReady || liveState === "active" || connectAbortRef.current) return;
    onError(null);
    setLiveAudioBlocked(false);
    const liveSelection = resolveEffectiveConversation(voicePrefs, voiceCaps, "live");
    if (liveSelection.blockedReason) {
      onError(liveSelection.blockedReason);
      showToast(liveSelection.blockedReason);
      return;
    }
    onBeforeMicStart?.();
    stopReadAloud();
    setLiveState("connecting");
    const controller = new AbortController();
    connectAbortRef.current = controller;
    const desiredAutoDispatch = liveAutoDispatch;
    const hadPreConnectOverride = scopedAutoDispatchOverride !== null;
    try {
      const options: StartVoiceLiveOptions = {
        targetSessionId: sessionId,
        model: liveSelection.model,
        voice: liveSelection.voice,
        profile: liveSelection.profile,
        instructions: liveSelection.instructions,
        autoDispatch: desiredAutoDispatch,
        audioElement: audioRef.current,
        onSession: (client) => {
          liveClientRef.current = client;
        },
        signal: controller.signal,
        callbacks: {
          onSnapshot: (snap) => {
            setSidebandConnected(snap.sideband_connected);
            setLiveCaptions(snap.transcript);
            setReceipts(snap.receipts);
            if (typeof snap.auto_dispatch === "boolean") {
              setAutoDispatchOverride({
                scopeKey: sessionScopeKey,
                value: snap.auto_dispatch,
              });
            }
          },
          onTranscript: (entry) => {
            setLiveCaptions((prev) => {
              const idx = prev.findIndex((item) => item.entry_id === entry.entry_id);
              if (idx >= 0) {
                const updated = [...prev];
                updated[idx] = entry;
                return updated.slice(-16);
              }
              return [...prev, entry].slice(-16);
            });
          },
          onReceipt: (receipt) => {
            setReceipts((prev) => {
              const idx = prev.findIndex((r) => r.receipt_id === receipt.receipt_id);
              if (idx >= 0) {
                const updated = [...prev];
                updated[idx] = receipt;
                return updated;
              }
              return [receipt, ...prev];
            });
          },
          onDispatchModeChange: (autoDispatch) => {
            setAutoDispatchOverride({ scopeKey: sessionScopeKey, value: autoDispatch });
          },
          onConnectionState: (st) => {
            if (typeof st.sideband_connected === "boolean") {
              setSidebandConnected(st.sideband_connected);
            }
            if (st.state === "unavailable") {
              liveClientRef.current = null;
              dismissPendingReceipts();
            }
            if (st.state === "disconnected" || st.state === "unavailable") {
              setLiveState("idle");
              setLiveMuted(false);
              setLiveAudioBlocked(false);
            }
          },
          onAudioBlocked: (blocked) => {
            setLiveAudioBlocked(blocked);
          },
          onError: (msg) => {
            onError(msg);
            showToast(msg);
          },
        },
      };

      let client = liveClientRef.current;
      const canReuse =
        client !== null &&
        !client.isEnded &&
        typeof client.connect === "function" &&
        (typeof client.matchesOptions !== "function" || client.matchesOptions(options));
      if (client && !canReuse) {
        liveClientRef.current = null;
        await client.close().catch(() => {});
        client = null;
      }

      if (client) {
        let reusedExisting = false;
        try {
          await client.connect(options);
          reusedExisting = true;
        } catch (reconnectErr) {
          if (controller.signal.aborted || !isStaleVoiceSessionError(reconnectErr)) {
            throw reconnectErr;
          }
          // Transparently discard stale/expired/invalid_state session and recreate cleanly.
          liveClientRef.current = null;
          await client.close().catch(() => {});
          client = await VoiceLiveClient.start(options);
        }
        if (
          reusedExisting &&
          !controller.signal.aborted &&
          hadPreConnectOverride &&
          typeof client.setAutoDispatch === "function" &&
          client.isAutoDispatch !== desiredAutoDispatch
        ) {
          try {
            const updated = await client.setAutoDispatch(desiredAutoDispatch);
            setAutoDispatchOverride({
              scopeKey: sessionScopeKey,
              value:
                typeof updated.auto_dispatch === "boolean"
                  ? updated.auto_dispatch
                  : desiredAutoDispatch,
            });
          } catch (syncErr) {
            const msg =
              syncErr instanceof Error ? syncErr.message : "Could not update live dispatch mode.";
            onError(msg);
            showToast(msg);
          }
        }
      } else {
        client = await VoiceLiveClient.start(options);
      }

      if (controller.signal.aborted) {
        await client.close();
        return;
      }
      liveClientRef.current = client;
      setLiveState("active");
    } catch (err) {
      if (liveClientRef.current?.isEnded) {
        liveClientRef.current = null;
      }
      if (controller.signal.aborted) {
        setLiveState("idle");
        return;
      }
      const msg = err instanceof Error ? err.message : "Could not connect OpenAI Realtime session.";
      setLiveState("error");
      onError(msg);
      showToast(msg);
    } finally {
      if (connectAbortRef.current === controller) {
        connectAbortRef.current = null;
      }
    }
  }, [
    audioRef,
    dismissPendingReceipts,
    inputReady,
    liveAutoDispatch,
    liveState,
    onBeforeMicStart,
    onError,
    scopedAutoDispatchOverride,
    sessionId,
    sessionScopeKey,
    voiceCaps,
    voicePrefs,
  ]);

  const toggleLiveAutoDispatch = useCallback(async () => {
    if (!liveAutoDispatchAllowed || liveAutoDispatchPending || liveState === "connecting") return;
    const previous = liveAutoDispatch;
    const next = !previous;
    const client = liveClientRef.current;
    if (liveState === "active" && client && !client.isEnded) {
      setLiveAutoDispatchPending(true);
      setAutoDispatchOverride({ scopeKey: sessionScopeKey, value: next });
      try {
        const updated = await client.setAutoDispatch(next);
        setAutoDispatchOverride({
          scopeKey: sessionScopeKey,
          value: typeof updated.auto_dispatch === "boolean" ? updated.auto_dispatch : next,
        });
      } catch (err) {
        setAutoDispatchOverride({ scopeKey: sessionScopeKey, value: previous });
        const msg = err instanceof Error ? err.message : "Could not update live dispatch mode.";
        onError(msg);
        showToast(msg);
      } finally {
        setLiveAutoDispatchPending(false);
      }
      return;
    }
    setAutoDispatchOverride({ scopeKey: sessionScopeKey, value: next });
  }, [
    liveAutoDispatch,
    liveAutoDispatchAllowed,
    liveAutoDispatchPending,
    liveState,
    onError,
    sessionScopeKey,
  ]);

  const toggleMute = useCallback(() => {
    setLiveMuted((prev) => {
      const next = !prev;
      liveClientRef.current?.setMuted(next);
      return next;
    });
  }, []);

  const resumeLiveAudio = useCallback(() => {
    void liveClientRef.current?.resumeAudio().then((ok) => {
      if (ok) setLiveAudioBlocked(false);
    });
  }, []);

  const interruptLivePlayback = useCallback(() => {
    liveClientRef.current?.interruptPlayback();
  }, []);

  const handleConfirmReceipt = useCallback(
    async (receiptId: string) => {
      const client = liveClientRef.current;
      if (!client || client.isEnded) {
        dismissPendingReceipt(receiptId);
        showToast("Live voice session has ended. Reconnect to dispatch.");
        return;
      }
      setReceiptBusyId(receiptId);
      try {
        const updated = await client.confirmReceipt(receiptId);
        if (updated) {
          setReceipts((prev) =>
            prev.map((r) => (r.receipt_id === updated.receipt_id ? updated : r)),
          );
        }
      } catch (err) {
        if (err instanceof VoiceLiveHttpError && err.status === 404) {
          dismissPendingReceipt(receiptId);
        }
        showToast(err instanceof Error ? err.message : "Failed to confirm dispatch.");
      } finally {
        setReceiptBusyId(null);
      }
    },
    [dismissPendingReceipt],
  );

  const handleCancelReceipt = useCallback(
    async (receiptId: string) => {
      const client = liveClientRef.current;
      if (!client || client.isEnded) {
        dismissPendingReceipt(receiptId);
        return;
      }
      setReceiptBusyId(receiptId);
      try {
        const updated = await client.cancelReceipt(receiptId);
        if (updated) {
          setReceipts((prev) =>
            prev.map((r) => (r.receipt_id === updated.receipt_id ? updated : r)),
          );
        } else {
          dismissPendingReceipt(receiptId);
        }
      } catch (err) {
        if (err instanceof VoiceLiveHttpError && (err.status === 404 || err.status === 400)) {
          dismissPendingReceipt(receiptId);
          return;
        }
        showToast(err instanceof Error ? err.message : "Failed to cancel dispatch.");
      } finally {
        setReceiptBusyId(null);
      }
    },
    [dismissPendingReceipt],
  );

  // Tear down WebRTC/sideband on unmount, session switch, or host/account switch.
  useEffect(() => {
    return () => {
      connectAbortRef.current?.abort();
      connectAbortRef.current = null;
      const client = liveClientRef.current;
      liveClientRef.current = null;
      if (client) void client.close();
    };
  }, [sessionId, voiceScope]);

  return {
    liveState,
    liveMuted,
    liveAudioBlocked,
    sidebandConnected,
    liveCaptions,
    receipts,
    receiptBusyId,
    liveAutoDispatchAllowed,
    liveAutoDispatch,
    liveAutoDispatchPending,
    startLiveConnection,
    stopLiveConnection,
    abortPendingConnect,
    toggleLiveAutoDispatch,
    toggleMute,
    resumeLiveAudio,
    interruptLivePlayback,
    handleConfirmReceipt,
    handleCancelReceipt,
  };
}
