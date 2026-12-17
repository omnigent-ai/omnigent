import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  importLocalSessions,
  type ImportedSessionRef,
  type LocalImportResult,
} from "@/lib/sessionsApi";
import { useSessionImportStore } from "./sessionImport";

vi.mock("@/lib/sessionsApi", () => ({ importLocalSessions: vi.fn() }));

const importMock = vi.mocked(importLocalSessions);

const DONE: LocalImportResult = {
  imported: 2,
  alreadyImported: 0,
  failed: 0,
  sessions: [],
  failures: [],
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
  useSessionImportStore.setState({
    importing: false,
    importedCount: 0,
    request: null,
    result: null,
    error: null,
  });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("useSessionImportStore", () => {
  it("exposes the in-flight import and the imported count until the stream settles", async () => {
    const stream = pendingImport();
    const queryClient = new QueryClient();
    const invalidate = spyInvalidate(queryClient);

    const run = useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "claude", limit: 25 }, queryClient);
    expect(useSessionImportStore.getState().importing).toBe(true);
    expect(importMock).toHaveBeenCalledWith("host_1", "claude", 25, expect.any(Function));

    stream.session({ id: "c1", title: "One" });
    stream.session({ id: "c2", title: null });
    expect(useSessionImportStore.getState().importedCount).toBe(2);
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

  it("keeps the imported count and records the message when the import fails", async () => {
    importMock.mockImplementation(async (_host, _source, _limit, onSession) => {
      onSession?.({ id: "c1", title: "One" });
      throw new Error("Host went offline");
    });

    await useSessionImportStore
      .getState()
      .start({ hostId: "host_1", source: "all", limit: 25 }, new QueryClient());

    const state = useSessionImportStore.getState();
    expect(state.importing).toBe(false);
    expect(state.error).toBe("Host went offline");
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
    );
    stream.resolve(DONE);
    await first;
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
