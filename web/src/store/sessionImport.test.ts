import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { markConversationRead } from "@/hooks/useUnseenConversations";
import {
  getSessionSlim,
  importLocalSessions,
  type ImportedSessionRef,
  type LocalImportResult,
} from "@/lib/sessionsApi";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { reloadConversation } from "@/store/chatStore";
import { useSessionImportStore } from "./sessionImport";

// Only the network call is faked; ApiError / importErrorFromException stay real
// so the store's mapping of a thrown error to an ImportErrorInfo is exercised.
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  importLocalSessions: vi.fn(),
  getSessionSlim: vi.fn(),
}));
vi.mock("@/store/chatStore", () => ({ reloadConversation: vi.fn() }));
vi.mock("@/hooks/useUnseenConversations", () => ({ markConversationRead: vi.fn() }));

const importMock = vi.mocked(importLocalSessions);
const reloadMock = vi.mocked(reloadConversation);
const sessionMock = vi.mocked(getSessionSlim);
const markReadMock = vi.mocked(markConversationRead);

const DONE: LocalImportResult = {
  imported: 2,
  alreadyImported: 0,
  failed: 0,
  sessions: [],
  failures: [],
  skipped: 0,
  skippedSessions: [],
  total: null,
  complete: true,
  error: null,
};

/** A stream the test settles by hand, so the in-flight state can be inspected. */
function pendingImport() {
  let resolve!: (result: LocalImportResult) => void;
  let onSession: ((s: ImportedSessionRef) => void) | undefined;
  importMock.mockImplementation((_host, _source, _limit, cb) => {
    onSession = cb;
    return new Promise<LocalImportResult>((res) => {
      resolve = res;
    });
  });
  return {
    resolve: (result: LocalImportResult) => resolve(result),
    session: (s: ImportedSessionRef) => onSession?.(s),
  };
}

function spyInvalidate(queryClient: QueryClient) {
  return vi.spyOn(queryClient, "invalidateQueries").mockResolvedValue(undefined);
}

beforeEach(() => {
  importMock.mockReset();
  reloadMock.mockReset().mockResolvedValue(undefined);
  sessionMock.mockReset();
  markReadMock.mockReset();
  useSessionImportStore.setState({
    importing: false,
    importedCount: 0,
    streamed: [],
    progress: null,
    request: null,
    result: null,
    error: null,
  });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("useSessionImportStore", () => {
  it("exposes the in-flight import and the imported sessions until the stream settles", async () => {
    const stream = pendingImport();
    const queryClient = new QueryClient();
    const invalidate = spyInvalidate(queryClient);

    const run = useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "claude", limit: 25 }, queryClient);
    expect(useSessionImportStore.getState().importing).toBe(true);
    expect(importMock).toHaveBeenCalledWith(
      "host_1",
      "claude",
      25,
      expect.any(Function),
      undefined,
      { onProgress: expect.any(Function) },
    );

    stream.session({ id: "c1", title: "One" });
    stream.session({ id: "c2", title: null });
    expect(useSessionImportStore.getState().importedCount).toBe(2);
    expect(useSessionImportStore.getState().streamed).toEqual([
      { id: "c1", title: "One" },
      { id: "c2", title: null },
    ]);
    expect(useSessionImportStore.getState().importing).toBe(true);

    stream.resolve(DONE);
    await run;
    const state = useSessionImportStore.getState();
    expect(state.importing).toBe(false);
    expect(state.result).toEqual(DONE);
    expect(state.error).toBeNull();
    expect(state.importedCount).toBe(2);
    expect(state.request).toEqual({ hostId: "host_1", source: "claude", limit: 25 });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["conversations"] });
  });

  it("keeps the imported count and records a classified error when the import fails", async () => {
    importMock.mockImplementation(async (_host, _source, _limit, onSession) => {
      onSession?.({ id: "c1", title: "One" });
      throw new Error("Host went offline");
    });

    await useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "all", limit: 25 }, new QueryClient());

    const state = useSessionImportStore.getState();
    expect(state.importing).toBe(false);
    // A plain Error (no import code) keeps its message and is offered for retry.
    expect(state.error).toEqual({
      code: null,
      message: "Host went offline",
      retryable: true,
      errorId: null,
      fixCommands: [],
      hostName: null,
    });
    expect(state.result).toBeNull();
    expect(state.importedCount).toBe(1);
  });

  it("passes an exact session id through and ignores a second start while importing", async () => {
    const stream = pendingImport();
    const queryClient = new QueryClient();
    spyInvalidate(queryClient);

    const first = useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "codex", limit: 25, sessionId: "thread-9" }, queryClient);
    await useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "codex", limit: 25 }, queryClient);

    expect(importMock).toHaveBeenCalledTimes(1);
    expect(importMock).toHaveBeenCalledWith(
      "host_1",
      "codex",
      25,
      expect.any(Function),
      "thread-9",
      { onProgress: expect.any(Function) },
    );
    stream.session({ id: "c1", title: "One" });
    expect(reloadMock).not.toHaveBeenCalled();
    stream.resolve(DONE);
    await first;
    expect(sessionMock).not.toHaveBeenCalled();
  });

  it("drops cached copies of each session a forced import replaced and marks it read", async () => {
    reloadMock.mockRejectedValue(new Error("Snapshot fetch failed"));
    sessionMock.mockImplementation(async (id) => {
      if (id === "c1") return { createdAt: 1_700_000_000, updatedAt: 1_700_000_123 } as Session;
      if (id === "c2") return { createdAt: 1_700_000_050 } as Session;
      throw new Error("Session lookup failed");
    });
    const stream = pendingImport();
    const queryClient = new QueryClient();
    const invalidate = spyInvalidate(queryClient);

    const run = useSessionImportStore
      .getState()
      .start(
        { hostId: "host_1", source: "claude", limit: 25, sessionId: "thread-9", force: true },
        queryClient,
      );
    expect(importMock).toHaveBeenCalledWith(
      "host_1",
      "claude",
      25,
      expect.any(Function),
      "thread-9",
      { onProgress: expect.any(Function), force: true },
    );

    stream.session({ id: "c1", title: "One" });
    stream.session({ id: "c2", title: "Two" });
    stream.session({ id: "c3", title: "Three" });
    expect(reloadMock).toHaveBeenCalledWith("c1");
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["session", "c1"] });
    stream.resolve(DONE);
    await run;
    expect(markReadMock.mock.calls).toEqual([
      ["c1", 1_700_000_123],
      ["c2", 1_700_000_050],
    ]);
    expect(useSessionImportStore.getState().result).toEqual(DONE);
    expect(useSessionImportStore.getState().error).toBeNull();
  });

  it("ignores force when importing recent sessions", async () => {
    importMock.mockImplementation(async (_host, _source, _limit, onSession) => {
      onSession?.({ id: "c1", title: "One" });
      return DONE;
    });
    const queryClient = new QueryClient();
    spyInvalidate(queryClient);

    await useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "claude", limit: 25, force: true }, queryClient);

    expect(importMock).toHaveBeenCalledWith(
      "host_1",
      "claude",
      25,
      expect.any(Function),
      undefined,
      { onProgress: expect.any(Function) },
    );
    expect(reloadMock).not.toHaveBeenCalled();
    expect(markReadMock).not.toHaveBeenCalled();
  });

  it("refreshes only after imported rows arrive, coalescing each batch for 5s", async () => {
    vi.useFakeTimers();
    const stream = pendingImport();
    const queryClient = new QueryClient();
    const invalidate = spyInvalidate(queryClient);

    const run = useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "all", limit: 25 }, queryClient);
    expect(invalidate).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(invalidate).not.toHaveBeenCalled();

    stream.session({ id: "c1", title: "One" });
    await vi.advanceTimersByTimeAsync(4000);
    stream.session({ id: "c2", title: "Two" });
    await vi.advanceTimersByTimeAsync(1000);
    expect(invalidate).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(20_000);
    expect(invalidate).toHaveBeenCalledTimes(1);

    stream.session({ id: "c3", title: "Three" });
    await vi.advanceTimersByTimeAsync(5000);
    expect(invalidate).toHaveBeenCalledTimes(2);

    stream.resolve(DONE);
    await run;
    // Completion still refreshes once, including any server writes without a row frame.
    expect(invalidate).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(20_000);
    expect(invalidate).toHaveBeenCalledTimes(3);
  });

  it("waits for a slow refresh before scheduling rows received during it", async () => {
    vi.useFakeTimers();
    const stream = pendingImport();
    const queryClient = new QueryClient();
    const invalidate = spyInvalidate(queryClient);
    let finishRefresh!: () => void;
    invalidate.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          finishRefresh = resolve;
        }),
    );

    const run = useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "all", limit: 25 }, queryClient);
    stream.session({ id: "c1", title: "One" });
    await vi.advanceTimersByTimeAsync(5000);
    expect(invalidate).toHaveBeenCalledTimes(1);

    stream.session({ id: "c2", title: "Two" });
    await vi.advanceTimersByTimeAsync(20_000);
    expect(invalidate).toHaveBeenCalledTimes(1);
    finishRefresh();
    await vi.advanceTimersByTimeAsync(4999);
    expect(invalidate).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(invalidate).toHaveBeenCalledTimes(2);

    stream.resolve(DONE);
    await run;
    expect(invalidate).toHaveBeenCalledTimes(3);
  });

  it("drops pending refreshes when the stream settles", async () => {
    vi.useFakeTimers();
    const stream = pendingImport();
    const queryClient = new QueryClient();
    const invalidate = spyInvalidate(queryClient);

    const run = useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "all", limit: 25 }, queryClient);
    stream.session({ id: "c1", title: "One" });
    stream.resolve(DONE);
    await run;
    expect(invalidate).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(20_000);
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("does not restart a pending refresh after the stream settles during a read", async () => {
    vi.useFakeTimers();
    const stream = pendingImport();
    const queryClient = new QueryClient();
    const invalidate = spyInvalidate(queryClient);
    let finishRefresh!: () => void;
    invalidate.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          finishRefresh = resolve;
        }),
    );

    const run = useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "all", limit: 25 }, queryClient);
    stream.session({ id: "c1", title: "One" });
    await vi.advanceTimersByTimeAsync(5000);
    stream.session({ id: "c2", title: "Two" });
    stream.resolve(DONE);
    await run;
    expect(invalidate).toHaveBeenCalledTimes(2);

    finishRefresh();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(invalidate).toHaveBeenCalledTimes(2);
    expect(vi.getTimerCount()).toBe(0);
  });
});
