import { afterEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "./identity";
import {
  ICE_DISCONNECT_GRACE_MS,
  isStaleVoiceSessionError,
  SNAPSHOT_READY_TIMEOUT_MS,
  VoiceLiveClient,
  VoiceLiveHttpError,
} from "./voiceLive";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn(), resolveSessionHost: vi.fn() }));

interface FakePeer {
  iceGatheringState: string;
  iceConnectionState: string;
  connectionState: string;
  localDescription: { sdp: string } | null;
  onconnectionstatechange: (() => void) | null;
  oniceconnectionstatechange: (() => void) | null;
  ontrack: ((event: unknown) => void) | null;
  addTrack: ReturnType<typeof vi.fn>;
  createDataChannel: ReturnType<typeof vi.fn>;
  createOffer: ReturnType<typeof vi.fn>;
  setLocalDescription: ReturnType<typeof vi.fn>;
  setRemoteDescription: ReturnType<typeof vi.fn>;
  close: ReturnType<typeof vi.fn>;
}

function makeFakePeer(): FakePeer {
  const peer: FakePeer = {
    iceGatheringState: "complete",
    iceConnectionState: "connected",
    connectionState: "connected",
    localDescription: { sdp: "v=0\r\noffer" },
    onconnectionstatechange: null,
    oniceconnectionstatechange: null,
    ontrack: null,
    addTrack: vi.fn(),
    createDataChannel: vi.fn(() => ({ readyState: "open", send: vi.fn() })),
    createOffer: vi.fn(async () => ({ type: "offer", sdp: "v=0\r\noffer" })),
    setLocalDescription: vi.fn(async () => {}),
    setRemoteDescription: vi.fn(async () => {}),
    close: vi.fn(),
  };
  return peer;
}

function stubWebSocket(
  onConstruct?: (ws: {
    readyState: number;
    onmessage?: (event: { data: string }) => void;
    onclose?: (event: { code: number }) => void;
    onerror?: () => void;
    close: ReturnType<typeof vi.fn>;
  }) => void,
) {
  class FakeWebSocket {
    static readonly OPEN = 1;
    readyState = 1;
    onmessage?: (event: { data: string }) => void;
    onclose?: (event: { code: number }) => void;
    onerror?: () => void;
    close = vi.fn();
    constructor() {
      onConstruct?.(this);
    }
  }
  vi.stubGlobal("WebSocket", FakeWebSocket);
}

describe("VoiceLiveClient", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it("releases late-granted mic, closes orphaned server session on initial connect failure, and forwards signal", async () => {
    const snapshot = { voice_session_id: "voice", expires_in_s: 600, transcript: [], receipts: [] };
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json(snapshot))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    let grant!: (stream: unknown) => void;
    const mic = vi.fn(
      () =>
        new Promise((resolve) => {
          grant = resolve;
        }),
    );
    const peer = vi.fn();
    const stop = vi.fn();
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: mic } });
    vi.stubGlobal("RTCPeerConnection", peer);
    let disconnect!: () => void;
    stubWebSocket((ws) => {
      disconnect = () => ws.onclose?.({ code: 1006 });
      queueMicrotask(() =>
        ws.onmessage?.({ data: JSON.stringify({ type: "snapshot", session: snapshot }) }),
      );
    });
    const controller = new AbortController();
    let client!: VoiceLiveClient;
    const start = VoiceLiveClient.start({
      targetSessionId: "chat",
      signal: controller.signal,
      onSession: (handle) => {
        client = handle;
      },
    });
    await vi.waitFor(() => expect(mic).toHaveBeenCalledTimes(1));
    // POST /v1/voice/sessions receives signal and pinnedRoutingKey on options (2-arg signature).
    expect(authenticatedFetch).toHaveBeenNthCalledWith(
      1,
      "/v1/voice/sessions",
      expect.objectContaining({
        method: "POST",
        signal: controller.signal,
        pinnedRoutingKey: undefined,
      }),
    );
    expect(vi.mocked(authenticatedFetch).mock.calls[0]).toHaveLength(2);

    disconnect();
    await expect(start).rejects.toThrow(/disconnected/i);
    grant({ getTracks: () => [{ stop }] });
    await Promise.resolve();
    expect(stop).toHaveBeenCalledTimes(1);
    expect(peer).not.toHaveBeenCalled();

    // Newly created server session was automatically closed to prevent orphaning.
    expect(client.isEnded).toBe(true);
    expect(authenticatedFetch).toHaveBeenCalledTimes(2);
    expect(authenticatedFetch).toHaveBeenLastCalledWith("/v1/voice/sessions/voice", {
      method: "DELETE",
      pinnedRoutingKey: undefined,
      retryRateLimited: true,
    });
    // Repeated close() is idempotent.
    await client.close();
    expect(authenticatedFetch).toHaveBeenCalledTimes(2);
  });

  it("tolerates transient ICE disconnected recovery within grace period and drops only if unrecovered or failed", async () => {
    vi.useFakeTimers();
    const snapshot = {
      voice_session_id: "voice_ice",
      expires_in_s: 600,
      transcript: [],
      receipts: [],
    };
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json(snapshot))
      .mockResolvedValueOnce(
        Response.json({ sideband_connected: true, sdp_answer: "v=0\r\nanswer" }),
      )
      .mockResolvedValueOnce(new Response(null, { status: 204 }));

    const stop = vi.fn();
    vi.stubGlobal("navigator", {
      mediaDevices: {
        getUserMedia: vi.fn(async () => ({
          getTracks: () => [{ stop }],
          getAudioTracks: () => [],
        })),
      },
    });
    const fakePeer = makeFakePeer();
    vi.stubGlobal(
      "RTCPeerConnection",
      vi.fn(function () {
        return fakePeer;
      }),
    );
    stubWebSocket((ws) => {
      queueMicrotask(() =>
        ws.onmessage?.({ data: JSON.stringify({ type: "snapshot", session: snapshot }) }),
      );
    });

    const onConnectionState = vi.fn();
    const client = await VoiceLiveClient.start({
      targetSessionId: "chat",
      callbacks: { onConnectionState },
    });

    // Transient ICE disconnect followed by recovery within grace period does NOT drop.
    fakePeer.iceConnectionState = "disconnected";
    fakePeer.oniceconnectionstatechange?.();
    await vi.advanceTimersByTimeAsync(ICE_DISCONNECT_GRACE_MS - 1_000);
    expect(stop).not.toHaveBeenCalled();

    fakePeer.iceConnectionState = "connected";
    fakePeer.oniceconnectionstatechange?.();
    await vi.advanceTimersByTimeAsync(ICE_DISCONNECT_GRACE_MS + 1_000);
    expect(stop).not.toHaveBeenCalled();
    expect(onConnectionState).not.toHaveBeenCalledWith(
      expect.objectContaining({ state: "disconnected" }),
    );

    // Unrecovered ICE disconnect drops once grace timer expires.
    fakePeer.iceConnectionState = "disconnected";
    fakePeer.oniceconnectionstatechange?.();
    await vi.advanceTimersByTimeAsync(ICE_DISCONNECT_GRACE_MS);
    expect(stop).toHaveBeenCalledTimes(1);
    expect(onConnectionState).toHaveBeenCalledWith({
      state: "disconnected",
      sideband_connected: false,
    });

    await client.close();
  });

  it("drops immediately on terminal ICE failed state", async () => {
    const snapshot = {
      voice_session_id: "voice_fail",
      expires_in_s: 600,
      transcript: [],
      receipts: [],
    };
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json(snapshot))
      .mockResolvedValueOnce(
        Response.json({ sideband_connected: true, sdp_answer: "v=0\r\nanswer" }),
      )
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    const stop = vi.fn();
    vi.stubGlobal("navigator", {
      mediaDevices: {
        getUserMedia: vi.fn(async () => ({
          getTracks: () => [{ stop }],
          getAudioTracks: () => [],
        })),
      },
    });
    const fakePeer = makeFakePeer();
    vi.stubGlobal(
      "RTCPeerConnection",
      vi.fn(function () {
        return fakePeer;
      }),
    );
    stubWebSocket((ws) => {
      queueMicrotask(() =>
        ws.onmessage?.({ data: JSON.stringify({ type: "snapshot", session: snapshot }) }),
      );
    });

    const onConnectionState = vi.fn();
    const client = await VoiceLiveClient.start({
      targetSessionId: "chat",
      callbacks: { onConnectionState },
    });
    fakePeer.iceConnectionState = "failed";
    fakePeer.oniceconnectionstatechange?.();
    expect(stop).toHaveBeenCalledTimes(1);
    expect(onConnectionState).toHaveBeenCalledWith({
      state: "disconnected",
      sideband_connected: false,
    });
    await client.close();
  });

  it("times out if initial WebSocket snapshot never arrives and cleans up the server session", async () => {
    vi.useFakeTimers();
    const snapshot = {
      voice_session_id: "voice_hang",
      expires_in_s: 600,
      transcript: [],
      receipts: [],
    };
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json(snapshot))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    vi.stubGlobal("navigator", {
      mediaDevices: { getUserMedia: vi.fn() },
    });
    vi.stubGlobal("RTCPeerConnection", vi.fn());
    stubWebSocket(); // Never emits a snapshot frame.

    const start = VoiceLiveClient.start({ targetSessionId: "chat" });
    const caught = start.catch((err) => err);
    await vi.advanceTimersByTimeAsync(SNAPSHOT_READY_TIMEOUT_MS);
    const error = await caught;
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toMatch(/timed out/i);
    expect(authenticatedFetch).toHaveBeenLastCalledWith("/v1/voice/sessions/voice_hang", {
      method: "DELETE",
      pinnedRoutingKey: undefined,
      retryRateLimited: true,
    });
  });

  it("ignores non-finite expires_in_s instead of scheduling an immediate drop", async () => {
    vi.useFakeTimers();
    const snapshot = {
      voice_session_id: "voice_nan",
      expires_in_s: Number.NaN,
      transcript: [],
      receipts: [],
    };
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json(snapshot))
      .mockResolvedValueOnce(
        Response.json({ sideband_connected: true, sdp_answer: "v=0\r\nanswer" }),
      )
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    const stop = vi.fn();
    vi.stubGlobal("navigator", {
      mediaDevices: {
        getUserMedia: vi.fn(async () => ({
          getTracks: () => [{ stop }],
          getAudioTracks: () => [],
        })),
      },
    });
    const fakePeer = makeFakePeer();
    vi.stubGlobal(
      "RTCPeerConnection",
      vi.fn(function () {
        return fakePeer;
      }),
    );
    stubWebSocket((ws) => {
      queueMicrotask(() =>
        ws.onmessage?.({ data: JSON.stringify({ type: "snapshot", session: snapshot }) }),
      );
    });

    const onConnectionState = vi.fn();
    const client = await VoiceLiveClient.start({
      targetSessionId: "chat",
      callbacks: { onConnectionState },
    });
    await vi.advanceTimersByTimeAsync(60_000);
    expect(stop).not.toHaveBeenCalled();
    expect(onConnectionState).not.toHaveBeenCalledWith(
      expect.objectContaining({ state: "disconnected" }),
    );
    await client.close();
  });

  it("tracks option matching and classifies stale HTTP statuses on reconnect", async () => {
    const snapshot = {
      voice_session_id: "voice_re",
      expires_in_s: 600,
      transcript: [],
      receipts: [],
    };
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json(snapshot))
      .mockResolvedValueOnce(
        Response.json({ sideband_connected: true, sdp_answer: "v=0\r\nanswer" }),
      )
      .mockResolvedValueOnce(
        Response.json({ error: { message: "invalid_state" } }, { status: 400 }),
      )
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    const stop = vi.fn();
    vi.stubGlobal("navigator", {
      mediaDevices: {
        getUserMedia: vi.fn(async () => ({
          getTracks: () => [{ stop }],
          getAudioTracks: () => [],
        })),
      },
    });
    const fakePeer = makeFakePeer();
    vi.stubGlobal(
      "RTCPeerConnection",
      vi.fn(function () {
        return fakePeer;
      }),
    );
    stubWebSocket((ws) => {
      queueMicrotask(() =>
        ws.onmessage?.({ data: JSON.stringify({ type: "snapshot", session: snapshot }) }),
      );
    });

    const client = await VoiceLiveClient.start({
      targetSessionId: "chat",
      model: "gpt-realtime",
      voice: "coral",
      profile: null,
      instructions: "Be brief.",
    });
    expect(
      client.matchesOptions({
        targetSessionId: "chat",
        model: "gpt-realtime",
        voice: "coral",
        profile: null,
        instructions: "Be brief.",
      }),
    ).toBe(true);
    expect(
      client.matchesOptions({
        targetSessionId: "chat",
        model: "gpt-realtime-2",
        voice: "coral",
        profile: null,
        instructions: "Be brief.",
      }),
    ).toBe(false);

    // Drop transport so we can reconnect.
    fakePeer.iceConnectionState = "failed";
    fakePeer.oniceconnectionstatechange?.();

    const reconnectErr = await client
      .connect({ targetSessionId: "chat" })
      .catch((err) => err as unknown);
    expect(reconnectErr).toBeInstanceOf(VoiceLiveHttpError);
    expect(isStaleVoiceSessionError(reconnectErr)).toBe(true);

    await client.close();
  });

  it("sends auto_dispatch on start, updates mid-session via PATCH, and handles dispatch_mode_updated WS events", async () => {
    const snapshot = {
      voice_session_id: "voice_auto",
      target_session_id: "chat",
      provider: "openai-live",
      model: "gpt-realtime",
      voice: "coral",
      state: "active",
      sideband_connected: true,
      auto_dispatch: true,
      expires_in_s: 600,
      transcript: [],
      receipts: [],
    };
    const updatedSnapshot = { ...snapshot, auto_dispatch: false };

    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json(snapshot))
      .mockResolvedValueOnce(
        Response.json({ sideband_connected: true, sdp_answer: "v=0\r\nanswer" }),
      )
      .mockResolvedValueOnce(Response.json(updatedSnapshot))
      .mockResolvedValueOnce(
        Response.json({ error: { message: "Auto-dispatch disabled by policy" } }, { status: 403 }),
      )
      .mockResolvedValueOnce(new Response(null, { status: 204 }));

    const stop = vi.fn();
    vi.stubGlobal("navigator", {
      mediaDevices: {
        getUserMedia: vi.fn(async () => ({
          getTracks: () => [{ stop }],
          getAudioTracks: () => [],
        })),
      },
    });
    const fakePeer = makeFakePeer();
    vi.stubGlobal(
      "RTCPeerConnection",
      vi.fn(function () {
        return fakePeer;
      }),
    );
    let socket!: { onmessage?: (event: { data: string }) => void };
    stubWebSocket((ws) => {
      socket = ws;
      queueMicrotask(() =>
        ws.onmessage?.({ data: JSON.stringify({ type: "snapshot", session: snapshot }) }),
      );
    });

    const onDispatchModeChange = vi.fn();
    const client = await VoiceLiveClient.start({
      targetSessionId: "chat",
      model: "gpt-realtime",
      voice: "coral",
      autoDispatch: true,
      callbacks: { onDispatchModeChange },
    });

    // POST /v1/voice/sessions includes auto_dispatch: true
    expect(authenticatedFetch).toHaveBeenNthCalledWith(
      1,
      "/v1/voice/sessions",
      expect.objectContaining({
        method: "POST",
        body: expect.stringContaining('"auto_dispatch":true'),
      }),
    );
    expect(client.isAutoDispatch).toBe(true);

    // Toggling autoDispatch does not invalidate matchesOptions
    expect(
      client.matchesOptions({
        targetSessionId: "chat",
        model: "gpt-realtime",
        voice: "coral",
        profile: null,
        instructions: null,
      }),
    ).toBe(true);

    // Mid-session PATCH updates state cleanly without closing WebRTC
    const patched = await client.setAutoDispatch(false);
    expect(authenticatedFetch).toHaveBeenNthCalledWith(
      3,
      "/v1/voice/sessions/voice_auto",
      expect.objectContaining({
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        pinnedRoutingKey: undefined,
        body: JSON.stringify({ auto_dispatch: false }),
      }),
    );
    expect(patched.auto_dispatch).toBe(false);
    expect(client.isAutoDispatch).toBe(false);
    expect(client.currentSnapshot?.auto_dispatch).toBe(false);
    expect(onDispatchModeChange).toHaveBeenCalledWith(false);
    expect(stop).not.toHaveBeenCalled();

    // Non-OK PATCH throws VoiceLiveHttpError and leaves internal state unchanged
    const patchErr = await client.setAutoDispatch(true).catch((err) => err as unknown);
    expect(patchErr).toBeInstanceOf(VoiceLiveHttpError);
    expect((patchErr as VoiceLiveHttpError).status).toBe(403);
    expect(client.isAutoDispatch).toBe(false);

    // Server-pushed WS dispatch_mode_updated updates snapshot and listener
    socket.onmessage?.({
      data: JSON.stringify({ type: "dispatch_mode_updated", auto_dispatch: true }),
    });
    expect(client.isAutoDispatch).toBe(true);
    expect(client.currentSnapshot?.auto_dispatch).toBe(true);
    expect(onDispatchModeChange).toHaveBeenLastCalledWith(true);

    await client.close();
  });
});
