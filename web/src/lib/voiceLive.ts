/**
 * OpenAI Realtime WebRTC + Server-Side Sideband browser client.
 *
 * Exchanges media directly with OpenAI over WebRTC via server-relayed SDP
 * negotiation (``POST /v1/voice/sessions/{id}/negotiate``), while subscribing
 * to normalized captions and server-owned delegation receipts over
 * ``WS /v1/voice/sessions/{id}/events``.
 *
 * Permanent API keys never enter the browser. Closing or interrupting playback
 * never cancels any running coding agent turn on the target Omnigent session.
 */

import { isDatabricksWorkspace, isHostRoutingEnabled, resolveWebSocketUrl } from "./host";
import { authenticatedFetch, resolveSessionHost } from "./identity";
import { clientRoutingKey, SLICE_KEY_PARAM } from "./routingKey";
import { getSessionHost, isHostKeyless } from "./sessionHost";
import { closeReasonRetryAfterMs, noteRateLimited, rateLimitWaitMs } from "./throttleWindow";
import { apiErrorFromResponse } from "./sessionsApi";

export type VoiceDelegationReceiptStatus =
  | "pending_confirmation"
  | "dispatching"
  | "accepted"
  | "denied"
  | "completed"
  | "failed"
  | "incomplete"
  | "uncertain"
  | "cancelled";

export interface VoiceDelegationReceipt {
  receipt_id: string;
  idempotency_key: string;
  voice_session_id: string;
  target_session_id: string;
  action: string;
  status: VoiceDelegationReceiptStatus;
  turn_status?: string | null;
  instruction: string;
  message_preview: string;
  session_item_id: string | null;
  summary: string | null;
  created_at: number;
  updated_at: number;
}

export interface VoiceLiveTranscriptEntry {
  entry_id: string;
  role: "user" | "assistant" | "system";
  text: string;
  final: boolean;
  timestamp: number;
}

export interface VoiceLiveSessionSnapshot {
  voice_session_id: string;
  target_session_id: string;
  provider: string;
  model: string;
  voice: string;
  state: string;
  sideband_connected: boolean;
  auto_dispatch?: boolean;
  expires_in_s: number;
  transcript: VoiceLiveTranscriptEntry[];
  receipts: VoiceDelegationReceipt[];
}

export type VoiceLiveEvent =
  | { type: "snapshot"; session: VoiceLiveSessionSnapshot }
  | {
      type: "transcript";
      entry_id: string;
      role: VoiceLiveTranscriptEntry["role"];
      text: string;
      final: boolean;
      timestamp: number;
    }
  | {
      type: "delegation_confirmation_required" | "delegation_receipt_updated";
      receipt: VoiceDelegationReceipt;
    }
  | {
      type: "dispatch_mode_updated";
      auto_dispatch: boolean;
    }
  | {
      type: "connection_state";
      state: string;
      sideband_connected?: boolean;
    }
  | {
      type: "error" | "delegation_denied";
      message?: string;
      reason?: string;
    };

export interface VoiceLiveCallbacks {
  onSnapshot?: (snapshot: VoiceLiveSessionSnapshot) => void;
  onTranscript?: (entry: VoiceLiveTranscriptEntry) => void;
  onReceipt?: (receipt: VoiceDelegationReceipt) => void;
  onDispatchModeChange?: (autoDispatch: boolean) => void;
  onConnectionState?: (state: { state: string; sideband_connected?: boolean }) => void;
  onAudioBlocked?: (blocked: boolean) => void;
  onError?: (message: string) => void;
}

export interface StartVoiceLiveOptions {
  targetSessionId: string;
  model?: string | null;
  voice?: string | null;
  profile?: string | null;
  instructions?: string | null;
  autoDispatch?: boolean;
  audioElement?: HTMLAudioElement | null;
  onSession?: (client: VoiceLiveClient) => void;
  signal?: AbortSignal;
  callbacks?: VoiceLiveCallbacks;
}

export type VoiceLiveStartOptions = StartVoiceLiveOptions;

export class VoiceLiveHttpError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "VoiceLiveHttpError";
    this.status = status;
  }
}

export function isStaleVoiceSessionError(error: unknown): boolean {
  return (
    error instanceof VoiceLiveHttpError &&
    (error.status === 400 || error.status === 403 || error.status === 404)
  );
}

interface VoiceLiveSessionConfig {
  targetSessionId: string;
  model: string | null;
  voice: string | null;
  profile: string | null;
  instructions: string | null;
}

const ICE_GATHER_TIMEOUT_MS = 1_500;
export const ICE_DISCONNECT_GRACE_MS = 5_000;
export const SNAPSHOT_READY_TIMEOUT_MS = 15_000;

async function parseErrorDetail(res: Response, fallback: string): Promise<string> {
  try {
    const err = await apiErrorFromResponse(res);
    if (err.message.trim()) return err.message;
  } catch {
    // Non-JSON error response.
  }
  return fallback;
}

async function waitForIceGathering(pc: RTCPeerConnection, signal?: AbortSignal): Promise<void> {
  if (pc.iceGatheringState === "complete" || typeof pc.addEventListener !== "function") {
    return;
  }
  await new Promise<void>((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      pc.removeEventListener("icegatheringstatechange", onStateChange);
      signal?.removeEventListener("abort", finish);
      resolve();
    };
    const onStateChange = () => {
      if (pc.iceGatheringState === "complete") finish();
    };
    const timer = setTimeout(finish, ICE_GATHER_TIMEOUT_MS);
    pc.addEventListener("icegatheringstatechange", onStateChange);
    signal?.addEventListener("abort", finish, { once: true });
  });
}

function normalizeConfig(
  options: Pick<
    StartVoiceLiveOptions,
    "targetSessionId" | "model" | "voice" | "profile" | "instructions"
  >,
): VoiceLiveSessionConfig {
  return {
    targetSessionId: options.targetSessionId,
    model: options.model ?? null,
    voice: options.voice ?? null,
    profile: options.profile ?? null,
    instructions: options.instructions ?? null,
  };
}

export function supportsWebRtcLive(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof RTCPeerConnection !== "undefined" &&
    typeof navigator !== "undefined" &&
    typeof navigator.mediaDevices?.getUserMedia === "function"
  );
}

/** A Live sideband socket closed by the server's rate limiter. */
const RATE_LIMITED_CLOSE_CODE = 1013;

/** Wait out the page's open rate-limit window before dialing a socket. */
async function waitOutRateLimitWindow(signal: AbortSignal): Promise<void> {
  signal.throwIfAborted();
  const waitMs = rateLimitWaitMs();
  if (waitMs <= 0) return;
  await new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", cancel);
      resolve();
    }, waitMs);
    const cancel = () => {
      clearTimeout(timer);
      reject(signal.reason);
    };
    signal.addEventListener("abort", cancel, { once: true });
  });
}

export class VoiceLiveClient {
  readonly voiceSessionId: string;
  private readonly path: string;
  private readonly routingKey: string | null | undefined;
  private readonly config: VoiceLiveSessionConfig;
  private autoDispatch: boolean;
  private snapshot: VoiceLiveSessionSnapshot | null;
  private activeCallbacks: VoiceLiveCallbacks | null = null;
  private transport: AbortController | null = null;
  private mediaStream: MediaStream | null = null;
  private dataChannel: RTCDataChannel | null = null;
  private audioElement: HTMLAudioElement | null = null;
  private ended = false;
  private connectedBefore = false;

  private constructor(
    id: string,
    routingKey: string | null | undefined,
    config: VoiceLiveSessionConfig,
    autoDispatch: boolean,
    snapshot: VoiceLiveSessionSnapshot,
  ) {
    this.voiceSessionId = id;
    this.path = `/v1/voice/sessions/${encodeURIComponent(id)}`;
    this.routingKey = routingKey;
    this.config = config;
    this.autoDispatch = autoDispatch;
    this.snapshot = snapshot;
  }

  get isEnded(): boolean {
    return this.ended;
  }

  get isAutoDispatch(): boolean {
    return this.autoDispatch;
  }

  get currentSnapshot(): VoiceLiveSessionSnapshot | null {
    return this.snapshot;
  }

  matchesOptions(
    options: Pick<
      StartVoiceLiveOptions,
      "targetSessionId" | "model" | "voice" | "profile" | "instructions"
    >,
  ): boolean {
    const next = normalizeConfig(options);
    return (
      this.config.targetSessionId === next.targetSessionId &&
      this.config.model === next.model &&
      this.config.voice === next.voice &&
      this.config.profile === next.profile &&
      this.config.instructions === next.instructions
    );
  }

  static async start(options: StartVoiceLiveOptions): Promise<VoiceLiveClient> {
    if (!supportsWebRtcLive()) throw new Error("Live WebRTC voice is unavailable in this browser.");
    let routingKey: string | null | undefined;
    if (isHostRoutingEnabled()) {
      await resolveSessionHost(options.targetSessionId);
      const host = getSessionHost(options.targetSessionId);
      routingKey =
        host && isDatabricksWorkspace() && isHostKeyless(host)
          ? null
          : (host ?? clientRoutingKey());
    }
    options.signal?.throwIfAborted();
    const created = await authenticatedFetch("/v1/voice/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      signal: options.signal,
      pinnedRoutingKey: routingKey,
      retryRateLimited: true,
      body: JSON.stringify({
        target_session_id: options.targetSessionId,
        profile: options.profile,
        model: options.model,
        voice: options.voice,
        auto_dispatch: Boolean(options.autoDispatch),
        ...(options.instructions ? { instructions: options.instructions } : {}),
      }),
    });
    if (!created.ok) {
      throw new VoiceLiveHttpError(
        created.status,
        await parseErrorDetail(created, "Could not create live voice session."),
      );
    }
    const snapshot = (await created.json()) as VoiceLiveSessionSnapshot;
    const initialAutoDispatch =
      typeof snapshot.auto_dispatch === "boolean"
        ? snapshot.auto_dispatch
        : Boolean(options.autoDispatch);
    const client = new VoiceLiveClient(
      snapshot.voice_session_id,
      routingKey,
      normalizeConfig(options),
      initialAutoDispatch,
      snapshot,
    );
    if (options.signal?.aborted) {
      await client.close();
      options.signal.throwIfAborted();
    }
    options.onSession?.(client);
    options.callbacks?.onSnapshot?.(snapshot);
    try {
      await client.connect(options);
    } catch (err) {
      await client.close();
      throw err;
    }
    return client;
  }

  async connect({ signal, callbacks, audioElement }: StartVoiceLiveOptions): Promise<void> {
    signal?.throwIfAborted();
    if (this.ended || this.transport) throw new Error("Voice session is unavailable.");
    const transport = new AbortController();
    this.transport = transport;
    this.activeCallbacks = callbacks ?? null;
    let ws: WebSocket | undefined;
    let pc: RTCPeerConnection | undefined;
    let audio: HTMLAudioElement | undefined = audioElement ?? undefined;
    let ownsAudio = false;
    let deadline: ReturnType<typeof setTimeout> | undefined;
    let snapshotTimer: ReturnType<typeof setTimeout> | undefined;
    let iceGraceTimer: ReturnType<typeof setTimeout> | undefined;
    const clearIceGraceTimer = () => {
      if (iceGraceTimer !== undefined) {
        clearTimeout(iceGraceTimer);
        iceGraceTimer = undefined;
      }
    };
    const abort = () => transport.abort(signal?.reason);
    const drop = (reason = "Live voice disconnected. Microphone released.") => {
      if (transport.signal.aborted) return;
      transport.abort(new Error(reason));
      callbacks?.onConnectionState?.({ state: "disconnected", sideband_connected: false });
    };
    transport.signal.addEventListener(
      "abort",
      () => {
        clearTimeout(deadline);
        clearTimeout(snapshotTimer);
        clearIceGraceTimer();
        signal?.removeEventListener("abort", abort);
        this.transport = null;
        this.activeCallbacks = null;
        this.mediaStream?.getTracks().forEach((track) => track.stop());
        this.mediaStream = null;
        this.dataChannel = null;
        this.audioElement = null;
        ws?.close();
        pc?.close();
        if (audio) {
          audio.pause();
          audio.srcObject = null;
          if (ownsAudio && audio.parentNode) {
            audio.parentNode.removeChild(audio);
          }
        }
        callbacks?.onAudioBlocked?.(false);
      },
      { once: true },
    );
    signal?.addEventListener("abort", abort, { once: true });

    try {
      if (this.connectedBefore) {
        const snapshot = await authenticatedFetch(this.path, {
          signal: transport.signal,
          pinnedRoutingKey: this.routingKey,
        });
        if (!snapshot.ok) {
          if (snapshot.status === 400 || snapshot.status === 403 || snapshot.status === 404) {
            callbacks?.onConnectionState?.({ state: "unavailable" });
          }
          throw new VoiceLiveHttpError(
            snapshot.status,
            await parseErrorDetail(snapshot, "Voice session unavailable."),
          );
        }
      }
      this.connectedBefore = true;
      transport.signal.throwIfAborted();
      const eventsPath = `${this.path}/events`;
      const url = this.routingKey
        ? `${eventsPath}?${SLICE_KEY_PARAM}=${encodeURIComponent(this.routingKey)}`
        : eventsPath;
      await waitOutRateLimitWindow(transport.signal);
      const socket = new WebSocket(resolveWebSocketUrl(url, { unkeyed: this.routingKey === null }));
      ws = socket;
      const snapshotReady = new Promise<void>((resolve, reject) => {
        const rejectOnAbort = () =>
          reject(
            transport.signal.reason instanceof Error
              ? transport.signal.reason
              : new Error("Live voice connection aborted."),
          );
        transport.signal.addEventListener("abort", rejectOnAbort, { once: true });
        snapshotTimer = setTimeout(() => {
          drop("Timed out waiting for live voice session snapshot.");
        }, SNAPSHOT_READY_TIMEOUT_MS);
        socket.onclose = (event) => {
          if (event.code === RATE_LIMITED_CLOSE_CODE) {
            noteRateLimited(closeReasonRetryAfterMs(event.reason));
          }
          if (transport.signal.aborted) return;
          drop();
          if (event.code === 1008) callbacks?.onConnectionState?.({ state: "unavailable" });
        };
        socket.onerror = () => drop();
        socket.onmessage = (msg) => {
          if (transport.signal.aborted || typeof msg.data !== "string") return;
          let frame: Record<string, unknown>;
          try {
            frame = JSON.parse(msg.data);
          } catch {
            drop();
            return;
          }
          if (frame.type === "snapshot") {
            const snapshot = frame.session as VoiceLiveSessionSnapshot;
            this.snapshot = snapshot;
            if (typeof snapshot.auto_dispatch === "boolean") {
              this.autoDispatch = snapshot.auto_dispatch;
            }
            clearTimeout(snapshotTimer);
            snapshotTimer = undefined;
            clearTimeout(deadline);
            deadline = undefined;
            if (Number.isFinite(snapshot.expires_in_s) && snapshot.expires_in_s >= 0) {
              deadline = setTimeout(drop, Math.max(0, snapshot.expires_in_s * 1000));
            }
            callbacks?.onSnapshot?.(snapshot);
            transport.signal.removeEventListener("abort", rejectOnAbort);
            resolve();
          } else if (frame.type === "transcript") {
            callbacks?.onTranscript?.({
              entry_id: String(frame.entry_id),
              role: frame.role as VoiceLiveTranscriptEntry["role"],
              text: String(frame.text),
              final: frame.final === true,
              timestamp: Number(frame.timestamp),
            });
          } else if (
            frame.type === "delegation_confirmation_required" ||
            frame.type === "delegation_receipt_updated"
          ) {
            callbacks?.onReceipt?.(frame.receipt as VoiceDelegationReceipt);
          } else if (frame.type === "dispatch_mode_updated") {
            const autoDispatch = frame.auto_dispatch === true;
            this.autoDispatch = autoDispatch;
            if (this.snapshot) {
              this.snapshot = { ...this.snapshot, auto_dispatch: autoDispatch };
            }
            callbacks?.onDispatchModeChange?.(autoDispatch);
          } else if (frame.type === "connection_state") {
            if (frame.sideband_connected === false) drop();
            else
              callbacks?.onConnectionState?.({
                state: String(frame.state),
                sideband_connected: frame.sideband_connected === true,
              });
          } else if (frame.type === "error" || frame.type === "delegation_denied") {
            callbacks?.onError?.(String(frame.message ?? frame.reason));
          }
        };
      });
      await snapshotReady;
      transport.signal.throwIfAborted();
      const microphone = navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      const stream = await new Promise<MediaStream>((resolve, reject) => {
        const cancelled = () => reject(transport.signal.reason);
        transport.signal.addEventListener("abort", cancelled, { once: true });
        microphone.then((acquired) => {
          transport.signal.removeEventListener("abort", cancelled);
          if (transport.signal.aborted) acquired.getTracks().forEach((track) => track.stop());
          else {
            this.mediaStream = acquired;
            resolve(acquired);
          }
        }, reject);
      });
      transport.signal.throwIfAborted();
      pc = new RTCPeerConnection();
      const scheduleTransientDisconnect = () => {
        if (iceGraceTimer !== undefined) return;
        iceGraceTimer = setTimeout(() => {
          iceGraceTimer = undefined;
          if (transport.signal.aborted || !pc) return;
          const iceBad =
            pc.iceConnectionState === "disconnected" ||
            pc.iceConnectionState === "failed" ||
            pc.iceConnectionState === "closed";
          const connBad =
            pc.connectionState === "disconnected" ||
            pc.connectionState === "failed" ||
            pc.connectionState === "closed";
          if (iceBad || connBad) drop();
        }, ICE_DISCONNECT_GRACE_MS);
      };
      const maybeClearTransientDisconnect = () => {
        if (!pc) return;
        const iceHealthy =
          pc.iceConnectionState === "connected" ||
          pc.iceConnectionState === "completed" ||
          pc.iceConnectionState === "new" ||
          pc.iceConnectionState === "checking" ||
          pc.iceConnectionState === undefined;
        const connHealthy =
          pc.connectionState === "connected" ||
          pc.connectionState === "new" ||
          pc.connectionState === "connecting" ||
          pc.connectionState === undefined;
        if (iceHealthy && connHealthy) clearIceGraceTimer();
      };
      pc.onconnectionstatechange = () => {
        const state = pc?.connectionState;
        if (state === "failed" || state === "closed") {
          clearIceGraceTimer();
          drop();
        } else if (state === "disconnected") {
          scheduleTransientDisconnect();
        } else if (state === "connected") {
          maybeClearTransientDisconnect();
        }
      };
      pc.oniceconnectionstatechange = () => {
        const state = pc?.iceConnectionState;
        if (state === "failed" || state === "closed") {
          clearIceGraceTimer();
          drop();
        } else if (state === "disconnected") {
          scheduleTransientDisconnect();
        } else if (state === "connected" || state === "completed") {
          maybeClearTransientDisconnect();
        }
      };
      if (!audio) {
        audio = document.createElement("audio");
        audio.hidden = true;
        ownsAudio = true;
        if (document.body) document.body.appendChild(audio);
      }
      audio.autoplay = true;
      audio.muted = false;
      audio.setAttribute("playsinline", "");
      if ("playsInline" in audio) {
        (audio as HTMLAudioElement & { playsInline: boolean }).playsInline = true;
      }
      this.audioElement = audio;
      pc.ontrack = (event) => {
        if (transport.signal.aborted || !audio) return;
        const remoteStream =
          event.streams?.[0] ?? (event.track ? new MediaStream([event.track]) : null);
        if (!remoteStream) return;
        audio.srcObject = remoteStream;
        audio.muted = false;
        void Promise.resolve(audio.play()).then(
          () => {
            if (!transport.signal.aborted) callbacks?.onAudioBlocked?.(false);
          },
          () => {
            if (!transport.signal.aborted) callbacks?.onAudioBlocked?.(true);
          },
        );
      };
      for (const track of stream.getTracks()) pc.addTrack(track, stream);
      this.dataChannel = pc.createDataChannel("oai-events");
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      await waitForIceGathering(pc, transport.signal);
      transport.signal.throwIfAborted();
      const response = await authenticatedFetch(`${this.path}/negotiate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: transport.signal,
        pinnedRoutingKey: this.routingKey,
        retryRateLimited: true,
        body: JSON.stringify({ sdp: pc.localDescription?.sdp ?? offer.sdp }),
      });
      if (!response.ok) {
        if (response.status === 400 || response.status === 403 || response.status === 404) {
          callbacks?.onConnectionState?.({ state: "unavailable" });
        }
        throw new VoiceLiveHttpError(
          response.status,
          await parseErrorDetail(response, "Live voice negotiation failed."),
        );
      }
      const answer = await response.json();
      transport.signal.throwIfAborted();
      if (answer.sideband_connected !== true) throw new Error("Realtime sideband unavailable.");
      await pc.setRemoteDescription({ type: "answer", sdp: answer.sdp_answer });
      transport.signal.throwIfAborted();
      if (socket.readyState !== WebSocket.OPEN) throw new Error("Live event connection closed.");
      callbacks?.onConnectionState?.({ state: "active", sideband_connected: true });
    } catch (err) {
      transport.abort();
      throw err;
    }
  }

  setMuted(muted: boolean): void {
    for (const track of this.mediaStream?.getAudioTracks() ?? []) track.enabled = !muted;
  }

  async resumeAudio(): Promise<boolean> {
    const audio = this.audioElement;
    if (!audio) return false;
    audio.muted = false;
    try {
      await audio.play();
      return true;
    } catch {
      return false;
    }
  }

  interruptPlayback(): void {
    if (this.dataChannel?.readyState === "open") {
      this.dataChannel.send(JSON.stringify({ type: "response.cancel" }));
      this.dataChannel.send(JSON.stringify({ type: "output_audio_buffer.clear" }));
    }
  }

  /** Update per-session auto-dispatch mode mid-session without tearing down WebRTC. */
  async setAutoDispatch(autoDispatch: boolean): Promise<VoiceLiveSessionSnapshot> {
    const res = await authenticatedFetch(this.path, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      pinnedRoutingKey: this.routingKey,
      retryRateLimited: true,
      replaces: `${this.path}:auto_dispatch`,
      body: JSON.stringify({ auto_dispatch: autoDispatch }),
    });
    if (!res.ok) {
      throw new VoiceLiveHttpError(
        res.status,
        await parseErrorDetail(res, `Could not update dispatch mode (${res.status}).`),
      );
    }
    const snapshot = (await res.json()) as VoiceLiveSessionSnapshot;
    const nextAuto =
      typeof snapshot.auto_dispatch === "boolean" ? snapshot.auto_dispatch : autoDispatch;
    this.autoDispatch = nextAuto;
    this.snapshot = { ...snapshot, auto_dispatch: nextAuto };
    this.activeCallbacks?.onDispatchModeChange?.(nextAuto);
    return this.snapshot;
  }

  /** Explicitly confirm a pending delegation receipt so the server dispatches the turn. */
  async confirmReceipt(receiptId: string): Promise<VoiceDelegationReceipt | null> {
    const res = await authenticatedFetch(
      `${this.path}/receipts/${encodeURIComponent(receiptId)}/confirm`,
      {
        method: "POST",
        pinnedRoutingKey: this.routingKey,
        retryRateLimited: true,
        replaces: `${this.path}:receipt:${receiptId}`,
      },
    );
    if (!res.ok) {
      throw new VoiceLiveHttpError(
        res.status,
        await parseErrorDetail(res, `Could not confirm dispatch (${res.status})`),
      );
    }
    const body = (await res.json()) as { receipt?: VoiceDelegationReceipt };
    return body.receipt ?? null;
  }

  /** Cancel a pending delegation receipt without dispatching anything to the agent. */
  async cancelReceipt(receiptId: string): Promise<VoiceDelegationReceipt | null> {
    const res = await authenticatedFetch(
      `${this.path}/receipts/${encodeURIComponent(receiptId)}/cancel`,
      {
        method: "POST",
        pinnedRoutingKey: this.routingKey,
        retryRateLimited: true,
        replaces: `${this.path}:receipt:${receiptId}`,
      },
    );
    if (!res.ok) {
      throw new VoiceLiveHttpError(
        res.status,
        await parseErrorDetail(res, `Could not cancel dispatch (${res.status})`),
      );
    }
    const body = (await res.json()) as { receipt?: VoiceDelegationReceipt };
    return body.receipt ?? null;
  }

  /** End the live voice session and release mic/WebRTC/sideband without stopping coding work. */
  async close(): Promise<void> {
    if (this.ended) return;
    this.ended = true;
    this.transport?.abort();
    await authenticatedFetch(this.path, {
      method: "DELETE",
      pinnedRoutingKey: this.routingKey,
      retryRateLimited: true,
    }).catch(() => {});
  }
}
