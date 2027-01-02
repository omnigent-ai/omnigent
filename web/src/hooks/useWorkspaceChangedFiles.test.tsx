import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useEffect } from "react";
import type { ReactNode } from "react";
import { create } from "zustand";

vi.mock(import("@/lib/workspaceApi"), async (original) => ({
  ...(await original()),
  listDirectoryViaWorkspaceApi: vi.fn(async () => null),
  searchFilesViaWorkspaceApi: vi.fn(async () => null),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(),
  useSessionHostOnline: vi.fn(),
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: vi.fn(),
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: vi.fn(),
}));

import { useSessionHostOnline, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useSession } from "@/hooks/useSession";
import { useChatStore } from "@/store/chatStore";
import type { Session } from "@/lib/types";
import {
  type WorkspaceEnvironment,
  LISTING_ENTRY_LIMIT,
  MAX_RUNNER_OFFLINE_RETRIES,
  RunnerOfflineError,
  browseLocationBase,
  browseLocationSegment,
  finderQueryPrefix,
  isRunnerNotConnected,
  isRunnerUnavailable503,
  listingCutOff,
  looksLikeWorkspaceFilePath,
  readListingPages,
  relativizeToWorkspace,
  resolveChatFilePath,
  folderListingRetry,
  runnerOfflineRetryDelay,
  shouldRetryRunnerOffline,
  useCancelUnserveableWorkspaceReads,
  useSessionActive,
  useWorkspaceAllFiles,
  useWorkspaceChangedFiles,
  useWorkspaceDirectories,
  useWorkspaceDirectory,
  useWorkspaceEnvironment,
  useWorkspaceFileExists,
  useWorkspaceFileSearch,
  useWorkspaceServeable,
  fetchWorkspaceFileExists,
  fetchWorkspaceFolderListing,
  IgnoredFilesSearchError,
  listingIgnoredFiles,
  workspaceDirectoryQuery,
  useTrailingInvalidate,
  type WorkspaceAvailability,
} from "./useWorkspaceChangedFiles";
import { goToFileSearchState, goToFileStatusMessage } from "@/shell/goToFileSearchStatus";
import { ApiError } from "@/lib/apiError";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { listDirectoryViaWorkspaceApi, searchFilesViaWorkspaceApi } from "@/lib/workspaceApi";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { conversationRegistry } from "@/store/conversationRegistry";

const onlineMock = vi.mocked(useSessionRunnerOnline);
const hostOnlineMock = vi.mocked(useSessionHostOnline);
const sessionMock = vi.mocked(useSession);
const chatStoreMock = vi.mocked(useChatStore);
const fetchMock = vi.fn();

function stubSession(opts: { hostId?: string | null; createdAtSecondsAgo?: number } | null) {
  if (opts === null) {
    sessionMock.mockReturnValue({ session: null, isLoading: false, error: null });
    return;
  }
  const createdAt = Math.floor(Date.now() / 1000) - (opts.createdAtSecondsAgo ?? 0);
  sessionMock.mockReturnValue({
    session: {
      hostId: opts.hostId ?? "host_1",
      permissionLevel: null,
      createdAt,
    } as Session,
    isLoading: false,
    error: null,
  });
}

type StubStatus = "idle" | "running" | "waiting" | "failed";

function stubChatStore(conversationId: string | null = null, sessionStatus: StubStatus = "idle") {
  chatStoreMock.mockImplementation((selector: unknown) => {
    if (typeof selector === "function") {
      return (
        selector as (s: { conversationId: string | null; sessionStatus: StubStatus }) => unknown
      )({ conversationId, sessionStatus });
    }
    return undefined;
  });
}

function jsonResponse(body: unknown, status = 200): Response {
  const response = {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? "OK" : "Error",
    json: async () => body,
    // The body can be read again, so a clone is the same response.
    clone: () => response,
  };
  return response as unknown as Response;
}

function environmentResponse(root = "/workspace"): Response {
  return jsonResponse({ metadata: { root } });
}

function changedFilesResponse(): Response {
  return jsonResponse({ object: "list", data: [], has_more: false });
}

function filesystemListResponse(): Response {
  return jsonResponse({ object: "list", data: [], has_more: false });
}

/** Another 409 the same routes answer: a session whose agent bundle can't be loaded. */
const BUNDLE_CONFLICT_ERROR = {
  code: "conflict",
  message:
    "Cannot verify runtime support because this session's agent bundle could not be loaded. Restore or replace the bundle and retry.",
};

/** The server's 409 for a session whose sandbox is still launching. */
const UNBOUND_RUNNER_ERROR = {
  code: "conflict",
  message:
    "conversation 'conv_fresh' is not bound to a runner; resume the session to bind a registered runner",
};

function Wrap({ children }: { children: ReactNode }) {
  // retry: false — otherwise mocked 503s spin past the assertion
  // window. staleTime: 0 — force re-eval of `enabled` per render.
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 0 } },
  });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

function stableWrapper() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  );
}

function ChangedFilesProbe({ id }: { id: string | undefined }) {
  useWorkspaceChangedFiles(id);
  return null;
}

function AllFilesProbe({ id }: { id: string | undefined }) {
  useWorkspaceAllFiles(id);
  return null;
}

function DisabledAllFilesProbe({ id }: { id: string | undefined }) {
  useWorkspaceAllFiles(id, { enabled: false });
  return null;
}

function DisabledChangedFilesProbe({ id }: { id: string | undefined }) {
  useWorkspaceChangedFiles(id, { enabled: false });
  return null;
}

function EnvironmentProbe({ id }: { id: string | undefined }) {
  useWorkspaceEnvironment(id);
  return null;
}

function CancellingEnvironmentProbe({ id }: { id: string | undefined }) {
  useWorkspaceEnvironment(id);
  useCancelUnserveableWorkspaceReads(id);
  return null;
}

function EnvironmentDataProbe({
  id,
  onData,
}: {
  id: string | undefined;
  onData: (data: WorkspaceEnvironment) => void;
}) {
  const query = useWorkspaceEnvironment(id);
  useEffect(() => {
    if (query.isSuccess) onData(query.data);
  }, [query.isSuccess, query.data, onData]);
  return null;
}

function DisabledEnvironmentProbe({ id }: { id: string | undefined }) {
  useWorkspaceEnvironment(id, { enabled: false });
  return null;
}

function DirectoryProbe({ id, path }: { id: string | undefined; path: string | null }) {
  useWorkspaceDirectory(id, path);
  return null;
}

function FileSearchProbe({
  id,
  query,
  include,
  exclude,
  enabled = true,
}: {
  id: string | undefined;
  query: string;
  include?: string;
  exclude?: string;
  enabled?: boolean;
}) {
  useWorkspaceFileSearch(id, query, include, exclude, { enabled });
  return null;
}

function FileSearchTruncatedProbe({ id, query }: { id: string; query: string }) {
  const { data } = useWorkspaceFileSearch(id, query);
  return (
    <>
      <output data-testid="truncated">
        {data === undefined ? "pending" : String(data.truncated)}
      </output>
      <output data-testid="has-more">
        {data === undefined ? "pending" : String(data.hasMore)}
      </output>
    </>
  );
}

/** Go to File's status for a live search, as its dialog derives it. */
function GoToFileStatusProbe({ id, query }: { id: string; query: string }) {
  const search = useWorkspaceFileSearch(id, query);
  const serveable = useWorkspaceServeable(id);
  const state = goToFileSearchState({ ...search, query, searchedQuery: query, serveable });
  return (
    <>
      <output data-testid="phase">{state.phase}</output>
      <output data-testid="message">{goToFileStatusMessage(state, query, 0)}</output>
    </>
  );
}

function AllFilesPathsProbe({
  id,
  location,
  onPaths,
}: {
  id: string;
  location: string;
  onPaths: (paths: string[]) => void;
}) {
  const query = useWorkspaceAllFiles(id, {}, location);
  useEffect(() => {
    if (query.isSuccess) onPaths(query.data.data.map((f) => f.path));
  }, [query.isSuccess, query.data, onPaths]);
  return null;
}

function AllFilesProbeAt({ id, location }: { id: string; location: string }) {
  useWorkspaceAllFiles(id, {}, location);
  return null;
}

async function flushMicrotasks() {
  await Promise.resolve();
  await Promise.resolve();
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  // Default: no focused conversation, idle session. Existing tests
  // assume sessionActive is false (initial fetch from `enabled`, no
  // polling). The trailing-invalidate test overrides per-call.
  stubChatStore();
  hostOnlineMock.mockReturnValue(null);
  stubSession(null);
  // Every case starts with a workspace API that declines, whatever the last one set.
  vi.mocked(searchFilesViaWorkspaceApi).mockResolvedValue(null);
  vi.mocked(listDirectoryViaWorkspaceApi).mockResolvedValue(null);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

describe("useWorkspaceChangedFiles gating", () => {
  it("preserves optional repository identity, untracked lines and relative paths", async () => {
    onlineMock.mockReturnValue(true);
    const entries = [
      { path: "api/app.py", name: "app.py", repository_root: "api", untracked_lines: 4 },
      { path: "notes.md", name: "notes.md" },
    ].map((entry) => ({ ...entry, status: "modified", bytes: 12, modified_at: null }));
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(jsonResponse({ object: "list", data: entries, has_more: false }));
    const { result } = renderHook(() => useWorkspaceChangedFiles("conv_repos"), { wrapper: Wrap });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.data).toMatchObject(entries);
    expect(result.current.data?.data[1].repository_root).toBeUndefined();
    // Runners that predate untracked line counts omit the field.
    expect(result.current.data?.data[1].untracked_lines).toBeNull();
  });

  it("keeps the server's explanation of a 409 that isn't an unbound runner", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValueOnce(environmentResponse()).mockResolvedValueOnce(
      new Response(JSON.stringify({ error: BUNDLE_CONFLICT_ERROR }), {
        status: 409,
        statusText: "Conflict",
      }),
    );

    const { result } = renderHook(() => useWorkspaceChangedFiles("conv_bundle"), {
      wrapper: Wrap,
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).not.toBeInstanceOf(RunnerOfflineError);
    expect(result.current.error?.message).toBe(BUNDLE_CONFLICT_ERROR.message);
  });

  it("shows the reason the server relays for a failed runner scan", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(jsonResponse({ detail: "git status timed out after 5.0s" }, 502));

    const { result } = renderHook(() => useWorkspaceChangedFiles("conv_slow_git"), {
      wrapper: Wrap,
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error?.message).toBe("git status timed out after 5.0s");
  });

  it("does not fetch when the runner is offline and the host is also down", async () => {
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(false);
    fetchMock.mockResolvedValue(jsonResponse({ object: "list", data: [] }));

    render(
      <Wrap>
        <ChangedFilesProbe id="conv_dead" />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches when the runner is offline but the host can serve the workspace", async () => {
    // Runner-offline no longer disables the panel: the server reads the
    // workspace over the host tunnel, so the query must still fire.
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(true);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(changedFilesResponse());

    render(
      <Wrap>
        <ChangedFilesProbe id="conv_asleep" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    expect(fetchMock.mock.calls[1][0]).toBe(
      "/v1/sessions/conv_asleep/resources/environments/default/changes",
    );
  });

  it("fetches when the runner is offline but host liveness is still unknown", async () => {
    // Transient window (e.g. a stream push flipped the runner before host
    // liveness resolved): host `undefined` stays "unknown → serve" so the
    // query fires rather than blanking the panel; if the host is really
    // down it just 503s and shows the reconnect hint.
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(undefined);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(changedFilesResponse());

    render(
      <Wrap>
        <ChangedFilesProbe id="conv_unknown_host" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it("fetches when the runner is online", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(changedFilesResponse());

    render(
      <Wrap>
        <ChangedFilesProbe id="conv_live" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_live/resources/environments/default",
    );
    expect(fetchMock.mock.calls[1][0]).toBe(
      "/v1/sessions/conv_live/resources/environments/default/changes",
    );
  });

  it("aborts the prior conversation's changed-files request", async () => {
    onlineMock.mockReturnValue(true);
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 0 } },
    });
    let priorSignal: AbortSignal | undefined;
    let nextSignal: AbortSignal | undefined;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/environments/default")) {
        return Promise.resolve(environmentResponse());
      }
      if (url.includes("/conv_prior/") && url.endsWith("/changes")) {
        priorSignal = init?.signal ?? undefined;
        return new Promise<Response>(() => {});
      }
      if (url.includes("/conv_next/") && url.endsWith("/changes")) {
        nextSignal = init?.signal ?? undefined;
      }
      return Promise.resolve(changedFilesResponse());
    });

    const { rerender } = render(
      <QueryClientProvider client={queryClient}>
        <ChangedFilesProbe id="conv_prior" />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(priorSignal).toBeDefined());
    expect(priorSignal?.aborted).toBe(false);

    rerender(
      <QueryClientProvider client={queryClient}>
        <ChangedFilesProbe id="conv_next" />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(priorSignal?.aborted).toBe(true));
    await waitFor(() => expect(nextSignal).toBeDefined());
    expect(nextSignal?.aborted).toBe(false);
  });

  it("fetches when status is unknown (undefined)", async () => {
    // Don't block first render of healthy sessions before the
    // sidebar's /health batch has reported.
    onlineMock.mockReturnValue(undefined);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(changedFilesResponse());

    render(
      <Wrap>
        <ChangedFilesProbe id="conv_unknown" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_unknown/resources/environments/default",
    );
    expect(fetchMock.mock.calls[1][0]).toBe(
      "/v1/sessions/conv_unknown/resources/environments/default/changes",
    );
  });

  it("does not fetch changed files when the default environment is unavailable", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ metadata: {} }));

    render(
      <Wrap>
        <ChangedFilesProbe id="conv_no_fs" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await flushMicrotasks();

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_no_fs/resources/environments/default",
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("only preflights the environment when the runner is unavailable", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ error: { code: "runner_unavailable" } }, 503));

    render(
      <Wrap>
        <ChangedFilesProbe id="conv_asleep" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await flushMicrotasks();

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_asleep/resources/environments/default",
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("does not fetch when conversationId is undefined", async () => {
    onlineMock.mockReturnValue(true);

    render(
      <Wrap>
        <ChangedFilesProbe id={undefined} />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("surfaces the session's reach so the panel knows where it may navigate", async () => {
    // The panel decides whether to offer navigation at all from this field;
    // if it were dropped the control would never appear.
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(
      jsonResponse({
        metadata: {
          root: "/home/u/ws",
          home: "/home/u",
          reachable: {
            unconfined: true,
            roots: [{ path: "/home/u/ws", access: "write", origin: "cwd" }],
          },
        },
      }),
    );
    const results: WorkspaceEnvironment[] = [];

    render(
      <Wrap>
        <EnvironmentDataProbe id="conv_live" onData={(data) => results.push(data)} />
      </Wrap>,
    );
    await waitFor(() =>
      expect(results.at(-1)?.reachable).toEqual({
        unconfined: true,
        roots: [{ path: "/home/u/ws", access: "write", origin: "cwd" }],
      }),
    );
  });

  it("does not fetch when disabled by the caller", async () => {
    onlineMock.mockReturnValue(true);

    render(
      <Wrap>
        <DisabledChangedFilesProbe id="conv_live" />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("useWorkspaceAllFiles gating", () => {
  it("does not fetch when the runner is offline and the host is also down", async () => {
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(false);

    render(
      <Wrap>
        <AllFilesProbe id="conv_dead" />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches the filesystem listing when the runner is online", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(filesystemListResponse());

    render(
      <Wrap>
        <AllFilesProbe id="conv_live" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_live/resources/environments/default",
    );
    expect(fetchMock.mock.calls[1][0]).toBe(
      "/v1/sessions/conv_live/resources/environments/default/filesystem?limit=1000&order=asc",
    );
  });

  it("does not fetch the filesystem listing when the default environment is unavailable", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ metadata: {} }));

    render(
      <Wrap>
        <AllFilesProbe id="conv_no_fs" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await flushMicrotasks();

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_no_fs/resources/environments/default",
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("does not poll the root filesystem listing while the session is active", async () => {
    onlineMock.mockReturnValue(true);
    stubChatStore("conv_live", "running");
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(filesystemListResponse());

    render(
      <Wrap>
        <AllFilesProbe id="conv_live" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    try {
      vi.useFakeTimers();
      await vi.advanceTimersByTimeAsync(10_500);
    } finally {
      vi.useRealTimers();
    }
    await flushMicrotasks();

    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("does not fetch when disabled by the caller", async () => {
    onlineMock.mockReturnValue(true);

    render(
      <Wrap>
        <DisabledAllFilesProbe id="conv_live" />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("useWorkspaceAllFiles while ignored files are toggled", () => {
  it("keeps the root's rows up, but never under another session or folder", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockImplementation(async () => environmentResponse());
    const pending = new Promise<never>(() => {});
    // Only the first listing answers; every later one is still on its way.
    vi.mocked(listDirectoryViaWorkspaceApi).mockImplementation(
      async (session, path, _max, _signal, options) =>
        session === "conv_root" && path === "" && !options?.hideIgnored
          ? apiListing(["README.md"])
          : pending,
    );

    const { result, rerender } = renderHook(
      ({ id, location, hideIgnored }: { id: string; location: string; hideIgnored: boolean }) =>
        useWorkspaceAllFiles(id, { hideIgnored }, location),
      {
        wrapper: stableWrapper(),
        initialProps: { id: "conv_root", location: "", hideIgnored: false },
      },
    );
    await waitFor(() => expect(result.current.data?.data).toHaveLength(1));

    rerender({ id: "conv_root", location: "", hideIgnored: true });
    expect(result.current.data?.data.map((file) => file.path)).toEqual(["README.md"]);

    rerender({ id: "conv_root", location: "docs", hideIgnored: true });
    expect(result.current.data).toBeUndefined();
    rerender({ id: "conv_other", location: "", hideIgnored: true });
    expect(result.current.data).toBeUndefined();
  });
});

describe("useWorkspaceAllFiles without what Git ignores", () => {
  it.each([
    ["says so when the host left ignored files out", { ignoredHidden: true as const }, true],
    ["says nothing when the host listed everything", {}, undefined],
  ])("%s", async (_case, reported, expected) => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValueOnce(environmentResponse());
    vi.mocked(listDirectoryViaWorkspaceApi).mockResolvedValueOnce({
      ...apiListing(["README.md"]),
      ...reported,
    });

    const { result } = renderHook(
      () => useWorkspaceAllFiles(`conv_hidden_${expected}`, { hideIgnored: true }),
      { wrapper: Wrap },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.ignoredHidden).toBe(expected);
  });
});

describe("listingIgnoredFiles over a real listing query", () => {
  const pending = new Promise<never>(() => {});
  type Answer = "pending" | "error" | ReturnType<typeof apiListing>;
  /** Render the listing for `id`, answering each request with what `answer` gives it. */
  function listing(id: string, answer: (hideIgnored: boolean) => Answer, environment = true) {
    onlineMock.mockReturnValue(true);
    fetchMock.mockImplementation(async () =>
      environment ? environmentResponse() : jsonResponse({ metadata: {} }),
    );
    vi.mocked(listDirectoryViaWorkspaceApi).mockImplementation(
      async (_session, _path, _max, _signal, options) => {
        const answered = answer(options?.hideIgnored === true);
        if (answered === "pending") return pending;
        if (answered === "error") throw new Error("The host stopped answering.");
        return answered;
      },
    );
    return renderHook(
      ({ hideIgnored }: { hideIgnored: boolean }) => {
        const query = useWorkspaceAllFiles(id, { hideIgnored });
        return { query, ignored: listingIgnoredFiles(query) };
      },
      { wrapper: stableWrapper(), initialProps: { hideIgnored: true } },
    );
  }
  const everything = apiListing(["README.md", "build"]);
  const withoutIgnored = { ...apiListing(["README.md"]), ignoredHidden: true as const };

  it.each([
    {
      state: "no listing asked for yet",
      run: async () => {
        const { result } = listing("conv_ignored_idle", () => everything, false);
        await waitFor(() => expect(fetchMock).toHaveBeenCalled());
        await flushMicrotasks();
        return result.current;
      },
      expected: "unknown",
    },
    {
      state: "the listing on its way",
      run: async () => {
        const { result } = listing("conv_ignored_loading", () => "pending");
        await waitFor(() => expect(result.current.query.fetchStatus).toBe("fetching"));
        return result.current;
      },
      expected: "unknown",
    },
    {
      state: "rows kept from the listing with ignored files on",
      run: async () => {
        const { result, rerender } = listing("conv_ignored_kept", (hide) =>
          hide ? "pending" : everything,
        );
        rerender({ hideIgnored: false });
        await waitFor(() => expect(result.current.query.isSuccess).toBe(true));
        rerender({ hideIgnored: true });
        expect(result.current.query.isPlaceholderData).toBe(true);
        return result.current;
      },
      expected: "unknown",
    },
    {
      state: "a failed listing",
      run: async () => {
        const { result } = listing("conv_ignored_failed", () => "error");
        await waitFor(() => expect(result.current.query.isError).toBe(true));
        return result.current;
      },
      expected: "unknown",
    },
    {
      state: "a fresh listing that left ignored files out",
      run: async () => {
        const { result } = listing("conv_ignored_hidden", () => withoutIgnored);
        await waitFor(() => expect(result.current.query.isSuccess).toBe(true));
        return result.current;
      },
      expected: "hidden",
    },
    {
      state: "a fresh listing that couldn't leave them out",
      run: async () => {
        const { result } = listing("conv_ignored_included", () => everything);
        await waitFor(() => expect(result.current.query.isSuccess).toBe(true));
        return result.current;
      },
      expected: "included",
    },
  ])("says $expected for $state", async ({ run, expected }) => {
    expect((await run()).ignored).toBe(expected);
  });
});

describe("useWorkspaceEnvironment gating", () => {
  it("fetches the default environment when the runner is online", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ metadata: { root: "/workspace" } }));

    render(
      <Wrap>
        <EnvironmentProbe id="conv_live" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_live/resources/environments/default",
    );
  });

  it("marks the environment unavailable when the server omits metadata.root", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ metadata: {} }));
    const results: WorkspaceEnvironment[] = [];

    render(
      <Wrap>
        <EnvironmentDataProbe id="conv_live" onData={(data) => results.push(data)} />
      </Wrap>,
    );
    await waitFor(() =>
      expect(results.at(-1)).toEqual({
        available: false,
        root: null,
        home: null,
        reachable: null,
      }),
    );
  });

  it("surfaces metadata.home alongside root when the server reports it", async () => {
    // home drives "~" expansion for chat path-links; it must round-trip from
    // the environment payload into the query result.
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(
      jsonResponse({ metadata: { root: "/home/u/ws", home: "/home/u" } }),
    );
    const results: WorkspaceEnvironment[] = [];

    render(
      <Wrap>
        <EnvironmentDataProbe id="conv_live" onData={(data) => results.push(data)} />
      </Wrap>,
    );
    await waitFor(() =>
      expect(results.at(-1)).toEqual({
        available: true,
        root: "/home/u/ws",
        home: "/home/u",
        reachable: null,
      }),
    );
  });

  it("does not fetch when disabled by the caller", async () => {
    onlineMock.mockReturnValue(true);

    render(
      <Wrap>
        <DisabledEnvironmentProbe id="conv_live" />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not fetch when the runner is offline and the host is also down", async () => {
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(false);

    render(
      <Wrap>
        <EnvironmentProbe id="conv_dead" />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("reports a runner that isn't bound yet as offline, not as a bare 409", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ error: UNBOUND_RUNNER_ERROR }, 409));

    const { result } = renderHook(() => useWorkspaceEnvironment("conv_launching"), {
      wrapper: Wrap,
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toBeInstanceOf(RunnerOfflineError);
  });
});

describe("folderListingRetry", () => {
  it("never asks again after a refusal, which answers the same way every time", () => {
    for (const clientRetry of [undefined, true, 5, () => true]) {
      const retry = folderListingRetry(clientRetry);
      expect(retry(0, new ApiError("Outside reach", 403, null))).toBe(false);
      expect(retry(0, new ApiError("Outside the workspace", 400, null))).toBe(false);
    }
  });

  it("follows the client's own policy for failures another attempt might change", () => {
    const appDefault = folderListingRetry(undefined); // TanStack's three tries
    expect(appDefault(0, new ApiError("Bad Gateway", 502, null))).toBe(true);
    expect(appDefault(0, new ApiError("Slow down", 429, null))).toBe(true);
    expect(appDefault(0, new TypeError("Failed to fetch"))).toBe(true);
    expect(appDefault(3, new ApiError("Bad Gateway", 502, null))).toBe(false);
    expect(folderListingRetry(false)(0, new ApiError("Bad Gateway", 502, null))).toBe(false);
    expect(folderListingRetry(1)(1, new ApiError("Bad Gateway", 502, null))).toBe(false);

    // A client's own retry function is asked, with the failure count and the error.
    const asked: [number, Error][] = [];
    const retry = folderListingRetry((failureCount: number, error: Error) => {
      asked.push([failureCount, error]);
      return failureCount < 2;
    });
    const transient = new ApiError("Bad Gateway", 502, null);
    expect(retry(1, transient)).toBe(true);
    expect(retry(2, transient)).toBe(false);
    expect(asked).toEqual([
      [1, transient],
      [2, transient],
    ]);
  });
});

describe("useWorkspaceDirectory gating", () => {
  it("does not fetch when the runner is offline and the host is also down (on-demand expand)", async () => {
    // Lazy expand path — not poll spam, but still unserveable when both
    // the runner and host are down. Gated like the other workspace hooks.
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(false);

    render(
      <Wrap>
        <DirectoryProbe id="conv_dead" path="src" />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches the directory contents when the runner is online", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ object: "list", data: [] }));

    render(
      <Wrap>
        <DirectoryProbe id="conv_live" path="src/inner" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_live/resources/environments/default/filesystem/src/inner?limit=1000&order=asc",
    );
  });

  it("lists through the workspace API when it answers, with no REST request", async () => {
    onlineMock.mockReturnValue(true);
    vi.mocked(listDirectoryViaWorkspaceApi).mockResolvedValueOnce({
      data: [
        {
          id: "src/inner/a.ts",
          name: "a.ts",
          path: "src/inner/a.ts",
          type: "file",
          bytes: 3,
          modified_at: 1,
        },
        {
          id: "src/inner/lib",
          name: "lib",
          path: "src/inner/lib",
          type: "directory",
          bytes: null,
          modified_at: 1,
          leaf_directory_path: "src/inner/lib/deep",
        },
      ],
      hasMore: false,
    });

    const { result } = renderHook(() => useWorkspaceDirectory("conv_api", "src/inner"), {
      wrapper: Wrap,
    });

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data?.map((file) => file.path)).toEqual([
      "src/inner/a.ts",
      "src/inner/lib",
    ]);
    // A single-child chain's end carries over; a file has none.
    expect(result.current.data?.map((file) => file.leaf_directory_path)).toEqual([
      undefined,
      "src/inner/lib/deep",
    ]);
    expect(listDirectoryViaWorkspaceApi).toHaveBeenCalledWith(
      "conv_api",
      "src/inner",
      LISTING_ENTRY_LIMIT,
      // The query's own signal, so closing the folder stops its pages.
      expect.any(AbortSignal),
      {
        hideIgnored: false,
      },
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("lists a folder without what Git ignores apart from its full listing, marking ignored entries", async () => {
    onlineMock.mockReturnValue(true);
    vi.mocked(listDirectoryViaWorkspaceApi).mockImplementation(
      async (_session, _path, _max, _signal, options) => ({
        data: [
          ...(options?.hideIgnored
            ? []
            : [
                {
                  id: "src/build",
                  name: "build",
                  path: "src/build",
                  type: "directory" as const,
                  bytes: null,
                  modified_at: 1,
                  ignored: true as const,
                },
              ]),
          {
            id: "src/main.py",
            name: "main.py",
            path: "src/main.py",
            type: "file" as const,
            bytes: 1,
            modified_at: 1,
          },
        ],
        hasMore: false,
      }),
    );

    const { result } = renderHook(
      () => ({
        all: useWorkspaceDirectories("conv_ignored", ["src"]),
        hidden: useWorkspaceDirectories("conv_ignored", ["src"], "", 0, true),
      }),
      { wrapper: Wrap },
    );

    await waitFor(() => {
      expect(result.current.all.get("src")?.data).toBeDefined();
      expect(result.current.hidden.get("src")?.data).toBeDefined();
    });
    expect(result.current.all.get("src")?.data).toEqual([
      expect.objectContaining({ path: "src/build", ignored: true }),
      expect.not.objectContaining({ ignored: expect.anything() }),
    ]);
    expect(result.current.hidden.get("src")?.data?.map((file) => file.path)).toEqual([
      "src/main.py",
    ]);
    expect(vi.mocked(listDirectoryViaWorkspaceApi).mock.calls.map((call) => call[4])).toEqual(
      expect.arrayContaining([{ hideIgnored: false }, { hideIgnored: true }]),
    );
  });

  it("keeps a folder's rows up while ignored files are toggled, but not under another folder", async () => {
    onlineMock.mockReturnValue(true);
    const pending = new Promise<never>(() => {});
    vi.mocked(listDirectoryViaWorkspaceApi).mockImplementation(
      async (_session, path, _max, _signal, options) => {
        if (options?.hideIgnored || path !== "src") return pending;
        return {
          data: [
            {
              id: "src/main.py",
              name: "main.py",
              path: "src/main.py",
              type: "file" as const,
              bytes: 1,
              modified_at: 1,
            },
          ],
          hasMore: false,
        };
      },
    );

    const { result, rerender } = renderHook(
      ({ paths, hideIgnored }: { paths: string[]; hideIgnored: boolean }) =>
        useWorkspaceDirectories("conv_toggle", paths, "", 0, hideIgnored),
      // One client across rerenders, so the folder's first listing stays cached.
      { wrapper: stableWrapper(), initialProps: { paths: ["src"], hideIgnored: false } },
    );
    await waitFor(() => expect(result.current.get("src")?.data).toBeDefined());

    rerender({ paths: ["src", "docs"], hideIgnored: true });

    // The hidden listing is still on its way: `src` keeps its rows, `docs` borrows nothing.
    expect(result.current.get("src")?.data?.map((file) => file.path)).toEqual(["src/main.py"]);
    expect(result.current.get("docs")?.data).toBeUndefined();
  });

  it("does not fetch when path is null (pre-existing gate)", async () => {
    onlineMock.mockReturnValue(true);

    render(
      <Wrap>
        <DirectoryProbe id="conv_live" path={null} />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("workspaceDirectoryQuery", () => {
  it("keys a listing as the directory hooks do, adding a refresh token only once set", () => {
    expect(workspaceDirectoryQuery("conv", "src").queryKey).toEqual([
      "workspace-dir",
      "conv",
      "src",
      "",
    ]);
    expect(workspaceDirectoryQuery("conv", "src", "remote", 2).queryKey).toEqual([
      "workspace-dir",
      "conv",
      "src",
      "remote",
      2,
    ]);
    expect(workspaceDirectoryQuery("conv", "src").staleTime).toBe(5_000);
  });
});

describe("fetchWorkspaceFolderListing", () => {
  const page = (names: string[], hasMore: boolean, lastId: string | null = names.at(-1) ?? null) =>
    new Response(
      JSON.stringify({
        object: "list",
        data: names.map((name) => ({
          id: name,
          name,
          path: `src/${name}`,
          type: "file",
          bytes: null,
          modified_at: null,
        })),
        has_more: hasMore,
        last_id: lastId,
      }),
    );

  it("reads each page after the last, and says more remain at the limit", async () => {
    fetchMock.mockResolvedValueOnce(page(["a.ts", "b.ts"], true));
    fetchMock.mockResolvedValueOnce(page(["c.ts", "d.ts"], true));

    const listed = await fetchWorkspaceFolderListing("conv", "src", "", 4);

    // Paths are relative to the location the folder is read from.
    expect(listed.entries.map((entry) => entry.path)).toEqual([
      "src/a.ts",
      "src/b.ts",
      "src/c.ts",
      "src/d.ts",
    ]);
    expect(listed.hasMore).toBe(true);
    const asked = fetchMock.mock.calls.map(([input]) => new URL(String(input), "http://x"));
    expect(asked.map((url) => url.searchParams.get("after"))).toEqual([null, "b.ts"]);
    expect(asked.map((url) => url.searchParams.get("limit"))).toEqual(["4", "2"]);
  });

  it("stops at a cursor that doesn't move, rather than asking again", async () => {
    fetchMock.mockResolvedValueOnce(page(["a.ts"], true));
    fetchMock.mockResolvedValueOnce(page(["a.ts"], true));

    const listed = await fetchWorkspaceFolderListing("conv", "src", "", 10);

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(listed.hasMore).toBe(true);
  });

  it("asks the workspace API for the whole limit and keeps whether more remain", async () => {
    vi.mocked(listDirectoryViaWorkspaceApi).mockResolvedValueOnce({
      data: [
        { id: "src/a.ts", name: "a.ts", path: "src/a.ts", type: "file", bytes: 1, modified_at: 0 },
      ],
      hasMore: true,
    });

    const listed = await fetchWorkspaceFolderListing("conv", "src", "", 5000);

    expect(vi.mocked(listDirectoryViaWorkspaceApi).mock.calls.at(-1)?.slice(0, 3)).toEqual([
      "conv",
      "src",
      5000,
    ]);
    expect(listed).toEqual({
      entries: [expect.objectContaining({ path: "src/a.ts" })],
      hasMore: true,
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("folder listings past one page", () => {
  const entry = (name: string) => ({
    id: `experimental/${name}`,
    name,
    path: `experimental/${name}`,
    type: "directory",
    bytes: null,
    modified_at: null,
  });
  const page = (names: string[], hasMore: boolean, lastId = names.at(-1)) =>
    jsonResponse({
      object: "list",
      data: names.map(entry),
      has_more: hasMore,
      last_id: lastId === undefined ? null : `experimental/${lastId}`,
    });
  const listFolder = (id: string, signal = new AbortController().signal) =>
    workspaceDirectoryQuery(id, "experimental").queryFn({ signal });

  it("reads every page through the after cursor, so a late folder is listed", async () => {
    fetchMock
      .mockResolvedValueOnce(page(["d0000", "d0999"], true))
      .mockResolvedValueOnce(page(["d1000", "d1999"], true))
      .mockResolvedValueOnce(page(["late"], false));

    const entries = await listFolder("conv_pages");

    expect(entries.map((file) => file.name)).toEqual(["d0000", "d0999", "d1000", "d1999", "late"]);
    const urls = fetchMock.mock.calls.map(([url]) => new URL(String(url), "http://x"));
    expect(urls.map((url) => url.searchParams.get("after"))).toEqual([
      null,
      "experimental/d0999",
      "experimental/d1999",
    ]);
    expect(urls.every((url) => url.searchParams.get("limit") === "1000")).toBe(true);
  });

  it("asks for no page past the first once nobody waits for the listing", async () => {
    const controller = new AbortController();
    fetchMock.mockImplementationOnce(async (_url, init?: RequestInit) => {
      // The folder closes while its first page is on its way.
      controller.abort();
      expect(init?.signal).toBe(controller.signal);
      return page(["d0000", "d0999"], true);
    });

    await expect(listFolder("conv_closed", controller.signal)).rejects.toThrow();
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("pages the browsed folder's own listing too", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(page(["d0000"], true))
      .mockResolvedValueOnce(page(["zz"], false));
    let names: string[] = [];
    function Probe() {
      const query = useWorkspaceAllFiles("conv_root_pages");
      names = query.data?.data.map((file) => file.name) ?? [];
      return null;
    }

    render(
      <Wrap>
        <Probe />
      </Wrap>,
    );

    await waitFor(() => expect(names).toEqual(["d0000", "zz"]));
  });

  it("stops at a page that repeats its cursor, as from a server that ignores it", async () => {
    fetchMock.mockResolvedValue(page(["d0000", "d0999"], true));

    const entries = await listFolder("conv_stuck");

    expect(fetchMock).toHaveBeenCalledTimes(2);
    // The resent page is left out, and the folder still reads as cut off.
    expect(entries.map((file) => file.name)).toEqual(["d0000", "d0999"]);
    expect(listingCutOff(entries)).toBe(true);
  });

  it("keeps each entry once when the server starts over because the cursor's entry was deleted", async () => {
    // A server that starts from the top when the `after` entry is gone, as the hosts do.
    let names = Array.from({ length: 1500 }, (_, i) => `f${String(i).padStart(4, "0")}`);
    const listing = await readListingPages(async (after) => {
      const found = names.findIndex((name) => `experimental/${name}` === after);
      const start = found < 0 ? 0 : found + 1;
      const slice = names.slice(start, start + 1000);
      // Its first page's last entry is deleted before the second is asked for.
      if (after === null) names = names.filter((name) => name !== "f0999");
      return {
        object: "list",
        data: slice.map(entry),
        has_more: start + slice.length < names.length,
        last_id: `experimental/${slice.at(-1)}`,
      };
    });

    const ids = listing.data.map((file) => file.id);
    expect(new Set(ids).size).toBe(ids.length);
    expect(ids).toHaveLength(1500);
    expect(listing.has_more).toBe(false);
  });

  it("keeps has_more when a page arrives with no cursor to continue from", async () => {
    const listing = await readListingPages(async () => ({
      object: "list",
      data: [entry("d0000")],
      has_more: true,
      last_id: null,
    }));

    expect(listing?.has_more).toBe(true);
    expect(listing?.data).toHaveLength(1);
  });

  it("stops before asking again for a cursor it already asked for, keeping has_more", async () => {
    // The server cycles: after b it resends the page after d0, which ends on a.
    const pages: Record<string, string> = {
      "": "d0",
      "experimental/d0": "a",
      "experimental/a": "b",
      "experimental/b": "a",
    };
    const asked: string[] = [];
    const listing = await readListingPages(async (after) => {
      asked.push(after ?? "");
      const name = pages[after ?? ""]!;
      return {
        object: "list",
        data: [entry(name)],
        has_more: true,
        last_id: `experimental/${name}`,
      };
    });

    expect(asked).toEqual(["", "experimental/d0", "experimental/a", "experimental/b"]);
    expect(listing?.has_more).toBe(true);
    expect(listing?.data.map((file) => file.name)).toEqual(["d0", "a", "b"]);
  });

  it("fails the browsed folder's listing when a later page is gone", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(page(["d0000"], true))
      .mockResolvedValueOnce(jsonResponse({}, 404));
    let state: { isError: boolean; message?: string; data?: unknown } = { isError: false };
    function Probe() {
      const query = useWorkspaceAllFiles("conv_root_gone");
      state = { isError: query.isError, message: query.error?.message, data: query.data };
      return null;
    }

    render(
      <Wrap>
        <Probe />
      </Wrap>,
    );

    await waitFor(() => expect(state.isError).toBe(true));
    expect(state.message).toBe("the folder was removed while it was being listed");
    expect(state.data).toBeUndefined();
  });

  it("fails the listing when a later page fails", async () => {
    fetchMock
      .mockResolvedValueOnce(page(["d0000"], true))
      .mockResolvedValueOnce(jsonResponse({}, 500));

    await expect(listFolder("conv_fail")).rejects.toThrow("500");
  });

  it("stops at exactly the entry limit, keeping has_more, so the tree can say it's cut off", async () => {
    let calls = 0;
    const listing = await readListingPages(async () => {
      const start = calls++ * 1000;
      const names = Array.from({ length: 1000 }, (_, i) => `d${start + i}`);
      return {
        object: "list",
        data: names.map(entry),
        has_more: true,
        last_id: `experimental/${names.at(-1)}`,
      };
    });

    expect(calls).toBe(LISTING_ENTRY_LIMIT / 1000);
    expect(listing?.data).toHaveLength(LISTING_ENTRY_LIMIT);
    expect(listing?.has_more).toBe(true);
  });

  it("marks a folder cut off from has_more, not from how many entries it holds", async () => {
    fetchMock
      // More past the page, with no cursor to read it by.
      .mockResolvedValueOnce(
        jsonResponse({ object: "list", data: [entry("d0000")], has_more: true }),
      )
      .mockResolvedValueOnce(page(["d0000", "d0001"], false));

    expect(listingCutOff(await listFolder("conv_cut"))).toBe(true);
    expect(listingCutOff(await listFolder("conv_whole"))).toBe(false);
  });

  it("trims a last page that overshoots the limit, and marks the listing cut off", async () => {
    let calls = 0;
    const listing = await readListingPages(async () => {
      calls++;
      // Pages bigger than the endpoint's own, from a server that ignores `limit`: 51,000
      // entries in all, the last page saying it's the end.
      const names = Array.from({ length: 3000 }, (_, i) => `d${calls}_${i}`);
      return {
        object: "list",
        data: names.map(entry),
        has_more: calls * 3000 < 51_000,
        last_id: `experimental/${names.at(-1)}`,
      };
    });

    expect(listing?.data).toHaveLength(LISTING_ENTRY_LIMIT);
    expect(listing?.has_more).toBe(true);
    expect(listing?.last_id).toBe(listing?.data.at(-1)?.id);
  });
});

describe("useWorkspaceFileSearch gating", () => {
  it("does not fetch when disabled by the caller", async () => {
    onlineMock.mockReturnValue(true);

    render(
      <Wrap>
        <FileSearchProbe id="conv_live" query="main" enabled={false} />
      </Wrap>,
    );
    await flushMicrotasks();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches search results with query and glob filters when enabled", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ object: "list", data: [], has_more: false }));

    render(
      <Wrap>
        <FileSearchProbe
          id="conv_live"
          query=" main "
          include=" *.ts "
          exclude=" **/node_modules "
        />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_live/resources/environments/default/search?limit=500&q=main&include=*.ts&exclude=**%2Fnode_modules",
    );
  });
});

describe("useWorkspaceFileSearch through the workspace API", () => {
  function SearchPathsProbe({ location }: { location: string }) {
    const { data } = useWorkspaceFileSearch("conv_live", " main ", " *.ts ", "", {}, location);
    return (
      <>
        <output data-testid="paths">{data?.files.map((file) => file.path).join(",")}</output>
        <output data-testid="truncated">{String(data?.truncated)}</output>
      </>
    );
  }

  it("uses the API's answer, relative to the searched folder, without REST", async () => {
    onlineMock.mockReturnValue(true);
    // src/src/util.ts in the workspace: a nested folder named like the searched one.
    vi.mocked(searchFilesViaWorkspaceApi).mockResolvedValueOnce({
      data: [
        {
          id: "src/util.ts",
          name: "util.ts",
          path: "src/util.ts",
          type: "file",
          bytes: 1,
          modified_at: 1,
        },
      ],
      hasMore: false,
      truncated: true,
    });

    render(
      <Wrap>
        <SearchPathsProbe location="src" />
      </Wrap>,
    );

    await waitFor(() => expect(screen.getByTestId("paths").textContent).toBe("src/util.ts"));
    expect(screen.getByTestId("truncated")).toHaveTextContent("true");
    expect(searchFilesViaWorkspaceApi).toHaveBeenCalledWith(
      "conv_live",
      "main",
      {
        path: "src",
        include: "*.ts",
        exclude: "",
        limit: 500,
        includeGitIgnored: true,
        indexedOnly: false,
      },
      expect.any(AbortSignal),
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("doesn't fall back to REST, which can't leave ignored files out, for a search without them", async () => {
    onlineMock.mockReturnValue(true);
    vi.mocked(searchFilesViaWorkspaceApi).mockResolvedValueOnce(null);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(
      () => useWorkspaceFileSearch("conv_live", "main", "", "", { hideIgnored: true }, ""),
      {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toBeInstanceOf(IgnoredFilesSearchError);
    expect(result.current.data).toBeUndefined();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("recovers on its own once the API answers a search without ignored files again", async () => {
    onlineMock.mockReturnValue(true);
    vi.mocked(searchFilesViaWorkspaceApi)
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce({
        data: [
          {
            id: "src/main.ts",
            name: "main.ts",
            path: "src/main.ts",
            type: "file",
            bytes: 1,
            modified_at: 1,
          },
        ],
        hasMore: false,
        truncated: false,
      });
    // Retried as the app's queries are, without the wait between tries.
    const client = new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } });
    const { result } = renderHook(
      () => useWorkspaceFileSearch("conv_live", "main", "", "", { hideIgnored: true }, ""),
      {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.files.map((file) => file.path)).toEqual(["src/main.ts"]);
    expect(vi.mocked(searchFilesViaWorkspaceApi)).toHaveBeenCalledTimes(2);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("asks the API to leave out what Git ignores, and keeps that search apart", async () => {
    onlineMock.mockReturnValue(true);
    vi.mocked(searchFilesViaWorkspaceApi).mockResolvedValue({
      data: [],
      hasMore: false,
      truncated: false,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = renderHook(
      ({ hideIgnored }: { hideIgnored: boolean }) =>
        useWorkspaceFileSearch("conv_live", "main", "", "", { hideIgnored }, ""),
      {
        initialProps: { hideIgnored: true },
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    await waitFor(() => expect(searchFilesViaWorkspaceApi).toHaveBeenCalledTimes(1));
    rerender({ hideIgnored: false });
    await waitFor(() => expect(searchFilesViaWorkspaceApi).toHaveBeenCalledTimes(2));

    const asked = vi.mocked(searchFilesViaWorkspaceApi).mock.calls.map(([, , options]) => options);
    expect(asked.map((options) => options.includeGitIgnored)).toEqual([false, true]);
  });

  it("asks the API for Git's index alone when told to, and keeps that search apart", async () => {
    onlineMock.mockReturnValue(true);
    vi.mocked(searchFilesViaWorkspaceApi).mockResolvedValue({
      data: [],
      hasMore: false,
      truncated: true,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = renderHook(
      ({ indexedOnly }: { indexedOnly: boolean }) =>
        useWorkspaceFileSearch("conv_live", "main", "", "", { indexedOnly }, ""),
      {
        initialProps: { indexedOnly: true },
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    await waitFor(() => expect(searchFilesViaWorkspaceApi).toHaveBeenCalledTimes(1));
    rerender({ indexedOnly: false });
    await waitFor(() => expect(searchFilesViaWorkspaceApi).toHaveBeenCalledTimes(2));

    const asked = vi.mocked(searchFilesViaWorkspaceApi).mock.calls.map(([, , options]) => options);
    expect(asked.map((options) => options.indexedOnly)).toEqual([true, false]);
  });

  it("falls back to REST when the workspace API declines a folder search", async () => {
    onlineMock.mockReturnValue(true);
    vi.mocked(searchFilesViaWorkspaceApi).mockResolvedValueOnce(null);
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [
          {
            id: "src/b.ts",
            name: "b.ts",
            path: "src/b.ts",
            type: "file",
            bytes: 1,
            modified_at: 1,
          },
        ],
        has_more: false,
      }),
    );

    render(
      <Wrap>
        <SearchPathsProbe location="src" />
      </Wrap>,
    );

    // REST echoes the searched folder, which the hook strips.
    await waitFor(() => expect(screen.getByTestId("paths").textContent).toBe("b.ts"));
    expect(searchFilesViaWorkspaceApi).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/search/src?"),
      expect.anything(),
    );
  });

  it("searches a folder outside the workspace through REST only", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ object: "list", data: [], has_more: false }));

    render(
      <Wrap>
        <SearchPathsProbe location="/etc" />
      </Wrap>,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(searchFilesViaWorkspaceApi).not.toHaveBeenCalled();
  });
});

describe("useWorkspaceFileSearch truncation", () => {
  it("surfaces the server's truncated flag so a miss is not shown as definitive", async () => {
    // The server already reported that its scan budget ran out; the hook used
    // to drop that and hand the panel a bare empty list.
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(
      jsonResponse({ object: "list", data: [], has_more: false, truncated: true }),
    );

    render(
      <Wrap>
        <FileSearchTruncatedProbe id="conv_live" query="reyden" />
      </Wrap>,
    );

    await waitFor(() => expect(screen.getByTestId("truncated")).toHaveTextContent("true"));
    expect(screen.getByTestId("has-more")).toHaveTextContent("false");
  });

  it("reports has_more separately, so a full result page isn't shown as complete", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(
      jsonResponse({ object: "list", data: [], has_more: true, truncated: false }),
    );

    render(
      <Wrap>
        <FileSearchTruncatedProbe id="conv_live" query="src" />
      </Wrap>,
    );

    await waitFor(() => expect(screen.getByTestId("has-more")).toHaveTextContent("true"));
    expect(screen.getByTestId("truncated")).toHaveTextContent("false");
  });
});

describe("Go to File status from a live search", () => {
  // Liveness can lag: the runner may be gone, or the session may have no OS
  // environment, while the health signal still reads online or unknown.
  const unavailableText = "This session's files aren't available right now.";

  it("says the files are unavailable, not that nothing matched, on a 404 while online", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(new Response(null, { status: 404 }));

    render(
      <Wrap>
        <GoToFileStatusProbe id="conv_live" query="readme" />
      </Wrap>,
    );

    await waitFor(() => expect(screen.getByTestId("phase")).toHaveTextContent("unavailable"));
    expect(screen.getByTestId("message")).toHaveTextContent(unavailableText);
  });

  it("says the files are unavailable on a runner_unavailable 503 while liveness is unknown", async () => {
    onlineMock.mockReturnValue(undefined);
    fetchMock.mockResolvedValue(jsonResponse({ error: { code: "runner_unavailable" } }, 503));

    render(
      <Wrap>
        <GoToFileStatusProbe id="conv_live" query="readme" />
      </Wrap>,
    );

    await waitFor(() => expect(screen.getByTestId("phase")).toHaveTextContent("unavailable"));
    expect(screen.getByTestId("message")).toHaveTextContent(unavailableText);
  });

  it("says nothing matched only when the workspace answered with no files", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ object: "list", data: [], has_more: false }));

    render(
      <Wrap>
        <GoToFileStatusProbe id="conv_live" query="readme" />
      </Wrap>,
    );

    await waitFor(() => expect(screen.getByTestId("phase")).toHaveTextContent("settled"));
    expect(screen.getByTestId("message")).toHaveTextContent("No files match “readme”.");
  });

  it("cancels a search request that a newer query replaced", async () => {
    onlineMock.mockReturnValue(true);
    const signals: AbortSignal[] = [];
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.signal) signals.push(init.signal);
      return new Promise<Response>(() => {});
    });

    const { rerender } = render(
      <Wrap>
        <FileSearchTruncatedProbe id="conv_live" query="ap" />
      </Wrap>,
    );
    await waitFor(() => expect(signals).toHaveLength(1));
    rerender(
      <Wrap>
        <FileSearchTruncatedProbe id="conv_live" query="app" />
      </Wrap>,
    );
    await waitFor(() => expect(signals).toHaveLength(2));
    await waitFor(() => expect(signals[0].aborted).toBe(true));
    expect(signals[1].aborted).toBe(false);
  });
});

describe("useWorkspaceChangedFiles trailing-edge invalidate", () => {
  it("refetches once when the focused session transitions running → idle", async () => {
    // Repro: a prior change cut polling on idle, but the agent's last writes
    // may have landed in the runner registry after the most recent poll.
    // Without a trailing refetch, the panel stays stuck on stale data
    // until the user reloads the page.
    onlineMock.mockReturnValue(true);
    stubChatStore("conv_live", "running");
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValue(changedFilesResponse());

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 0 } },
    });
    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <ChangedFilesProbe id="conv_live" />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    // Status flips to idle: trailing invalidate should fire one more fetch.
    stubChatStore("conv_live", "idle");
    rerender(
      <QueryClientProvider client={qc}>
        <ChangedFilesProbe id="conv_live" />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(fetchMock.mock.calls[2][0]).toBe(
      "/v1/sessions/conv_live/resources/environments/default/changes",
    );
  });

  it("does not invalidate when status stays idle across renders", async () => {
    // Guard against a spurious refetch on every render — the trailing
    // edge only triggers on the active → idle transition.
    onlineMock.mockReturnValue(true);
    stubChatStore("conv_live", "idle");
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValue(changedFilesResponse());

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 0 } },
    });
    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <ChangedFilesProbe id="conv_live" />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    rerender(
      <QueryClientProvider client={qc}>
        <ChangedFilesProbe id="conv_live" />
      </QueryClientProvider>,
    );
    await flushMicrotasks();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("isRunnerUnavailable503", () => {
  // The crux of distinguishing "runner asleep" from other 503s: a 503 is
  // only treated as the offline runner when the body carries the app's
  // runner_unavailable code. A new session whose runner is still
  // connecting 503s with this same code, but the hook's retries let it
  // resolve before the hint shows — see the retry config.
  it("is true for the app's runner_unavailable error body", async () => {
    const res = jsonResponse({ error: { code: "runner_unavailable" } }, 503);
    expect(await isRunnerUnavailable503(res)).toBe(true);
  });

  it("is false for a different app error code at 503", async () => {
    // e.g. runner_capability_mismatch is also 503 but is not "offline".
    const res = jsonResponse({ error: { code: "runner_capability_mismatch" } }, 503);
    expect(await isRunnerUnavailable503(res)).toBe(false);
  });

  it("is false for a non-JSON 503 (gateway / front-door restart)", async () => {
    // The Databricks Apps front door returns 503 with an HTML body while
    // the app restarts — must NOT be read as the runner being offline.
    const res = {
      ok: false,
      status: 503,
      statusText: "Service Unavailable",
      json: async () => {
        throw new SyntaxError("Unexpected token < in JSON");
      },
    } as unknown as Response;
    expect(await isRunnerUnavailable503(res)).toBe(false);
  });

  it("does not consume a non-503 response body", async () => {
    const json = vi.fn(async () => {
      throw new Error("body must not be read");
    });
    const res = { ok: true, status: 200, statusText: "OK", json } as unknown as Response;

    expect(await isRunnerUnavailable503(res)).toBe(false);
    expect(json).not.toHaveBeenCalled();
  });
});

describe("isRunnerNotConnected", () => {
  it.each([
    ["the runner-offline 503", 503, { code: "runner_unavailable" }],
    ["the 409 for a runner not bound yet", 409, UNBOUND_RUNNER_ERROR],
  ])("is true for %s", async (_case, status, error) => {
    expect(await isRunnerNotConnected(jsonResponse({ error }, status))).toBe(true);
  });

  it.each([
    ["a different 503 code", 503, { code: "runner_capability_mismatch" }],
    ["another conflict, such as an agent bundle that can't be loaded", 409, BUNDLE_CONFLICT_ERROR],
    ["a different 409 code", 409, { ...UNBOUND_RUNNER_ERROR, code: "already_exists" }],
    ["another failure", 500, { code: "internal_error" }],
  ])("is false for %s", async (_case, status, error) => {
    expect(await isRunnerNotConnected(jsonResponse({ error }, status))).toBe(false);
  });

  it("leaves the body of another 409 for the caller to read", async () => {
    const res = new Response(JSON.stringify({ error: BUNDLE_CONFLICT_ERROR }), { status: 409 });

    expect(await isRunnerNotConnected(res)).toBe(false);
    expect(await res.json()).toEqual({ error: BUNDLE_CONFLICT_ERROR });
  });
});

describe("looksLikeWorkspaceFilePath", () => {
  it.each([
    // [input, expected, why]
    ["projects/dais-2026-outlines/foo.md", true, "nested relative path"],
    ["src/app/main.ts", true, "relative path with extension"],
    ["a/b", true, "minimal interior slash"],
    ["docs/Design Notes.md", true, "space inside a later segment is a valid filename"],
    ["", false, "empty string"],
    ["README", false, "bare filename, no directory segment"],
    ["git status", false, "command, no slash"],
    ["npm run build", false, "command, no slash"],
    ["git diff src/app", false, "whitespace before the first slash → command, not a path"],
    ["a/b?c=d", false, "query string → not a plain path"],
    ["a/b#frag", false, "fragment → not a plain path"],
    ["/etc/hosts", false, "absolute path (FileViewer rejects these)"],
    ["https://example.com/x", false, "URL"],
    ["file://a/b", false, "URL scheme"],
    ["a/", false, "trailing slash → empty basename"],
    ["a/b/", false, "trailing slash → empty final segment"],
    ["a//b", false, "empty interior segment"],
    ["../x/y", false, "parent-traversal segment"],
    ["a/./b", false, "current-dir segment"],
    ["/a", false, "leading slash → no parent segment"],
  ])("returns %o → %s (%s)", (input, expected) => {
    expect(looksLikeWorkspaceFilePath(input as string)).toBe(expected);
  });
});

describe("relativizeToWorkspace", () => {
  // The wire form decides the authorization level the server applies: an
  // absolute location is owner-gated (it can name any path on the host), a
  // relative one is not. So a folder INSIDE the workspace must go out
  // relative, or every collaborator browsing their own workspace gets a 403.
  it.each([
    [null, "/work/proj", "", "the root is the empty location"],
    ["/work/proj", "/work/proj", "", "the root itself normalizes to empty"],
    ["/work/proj/", "/work/proj", "", "a trailing slash on the root still matches"],
    ["/work/proj/src", "/work/proj", "src", "a child goes out relative"],
    ["/work/proj/src/ui", "/work/proj", "src/ui", "a deep child keeps its subpath"],
    ["/etc", "/work/proj", "/etc", "an outside path stays absolute"],
    ["/work/proj-old", "/work/proj", "/work/proj-old", "a name-prefixed sibling is NOT a child"],
    ["/work/proj", null, "/work/proj", "an unknown root cannot be relativized"],
  ])("%s under %s -> %s (%s)", (browsed, root, expected, why) => {
    expect(relativizeToWorkspace(browsed, root), why).toBe(expected);
  });
});

describe("resolveChatFilePath", () => {
  const ROOT = "/home/u/ws";
  const HOME = "/home/u";
  const rel = (path: string) => ({ path, trusted: false });
  const abs = (path: string) => ({ path, trusted: true });
  it.each([
    // [text, root, home, expected, why]
    ["src/app.ts", ROOT, HOME, rel("src/app.ts"), "plain relative path → unchanged"],
    ["foo.md", ROOT, HOME, rel("foo.md"), "bare relative basename → unchanged"],
    ["./foo.html", ROOT, HOME, rel("foo.html"), "leading ./ names the same relative file"],
    ["././src/app.ts", ROOT, HOME, rel("src/app.ts"), "repeated leading ./ → relative"],
    ["~/ws/foo.md", ROOT, HOME, abs("foo.md"), "tilde under root → root-level relative"],
    ["~/ws/src/app.ts", ROOT, HOME, abs("src/app.ts"), "tilde under root → nested relative"],
    ["/home/u/ws/src/app.ts", ROOT, HOME, abs("src/app.ts"), "absolute under root → relative"],
    ["/home/u/ws/foo.md", ROOT, HOME, abs("foo.md"), "absolute under root → root-level relative"],
    // Outside the workspace, a path stays host-absolute — the FileViewer and
    // filesystem API open those via base=host (files-panel browse-anywhere).
    ["/etc/hosts", ROOT, HOME, abs("/etc/hosts"), "absolute outside root → host-absolute"],
    ["~/other/x.md", ROOT, HOME, abs("/home/u/other/x.md"), "tilde outside root → host-absolute"],
    [
      "/home/u/ws-old/x.md",
      ROOT,
      HOME,
      abs("/home/u/ws-old/x.md"),
      "root-name-prefixed sibling is outside",
    ],
    ["/home/u/ws", ROOT, HOME, null, "the root dir itself, not a file"],
    ["/", ROOT, HOME, null, "the filesystem root, not a file"],
    ["~/ws", ROOT, HOME, null, "tilde expands to the root dir itself"],
    ["~/ws/foo.md", ROOT, null, null, "tilde with no home → unresolvable"],
    ["/home/u/ws/foo.md", null, HOME, null, "absolute with unknown root → unresolvable"],
    ["", ROOT, HOME, null, "empty string"],
    ["~/ws/foo.md", "/home/u/ws/", HOME, abs("foo.md"), "trailing-slash root tolerated"],
    // Interior traversal could land the fetch/FileViewer URL somewhere other
    // than the cited text claims — inside or outside the workspace alike.
    ["/home/u/ws/../etc/hosts", ROOT, HOME, null, "absolute with interior .. → unresolvable"],
    ["/home/u/ws/a/../../etc", ROOT, HOME, null, "absolute climbing above root → unresolvable"],
    ["/home/u/ws/./foo.md", ROOT, HOME, null, "absolute with '.' segment → unresolvable"],
    ["/home/u/ws/sub//foo.md", ROOT, HOME, null, "absolute with empty segment → unresolvable"],
    ["/etc/../home/u/secret", ROOT, HOME, null, "outside path with '..' → unresolvable"],
    ["/etc//hosts", ROOT, HOME, null, "outside path with empty segment → unresolvable"],
    ["/etc/ssl/", ROOT, HOME, null, "outside path with trailing slash → a directory form"],
    ["~/ws/../secret.md", ROOT, HOME, null, "tilde with interior .. → unresolvable"],
    ["a/../b.md", ROOT, HOME, null, "relative with '..' segment → unresolvable"],
    ["./../b.md", ROOT, HOME, null, "leading ./ before '..' → unresolvable"],
    ["./a/./b.md", ROOT, HOME, null, "leading ./ before an interior '.' → unresolvable"],
    ["./", ROOT, HOME, null, "the working folder itself, not a file"],
    ["./~/secret.md", ROOT, HOME, null, "leading ./ before '~' → unresolvable"],
    [".//etc/hosts", ROOT, HOME, null, "leading ./ before an absolute path → unresolvable"],
    // URLs / query / fragment can't name a workspace file — rejected up-front
    // so a trusted absolute path doesn't strip to a non-matching candidate.
    ["/home/u/ws/foo.md#L12", ROOT, HOME, null, "absolute with #fragment → unresolvable"],
    ["/home/u/ws/foo.md?x=1", ROOT, HOME, null, "absolute with ?query → unresolvable"],
    ["/etc/hosts#L1", ROOT, HOME, null, "outside path with #fragment → unresolvable"],
    ["https://example.com/x", ROOT, HOME, null, "URL → unresolvable"],
    ["C:\\Users\\u\\ws\\a.ts", ROOT, HOME, null, "Windows drive path → unresolvable"],
    ["C:/Users/u/ws/a.ts", ROOT, HOME, null, "Windows drive path, forward slashes"],
    ["\\\\host\\share\\a.ts", ROOT, HOME, null, "Windows UNC path → unresolvable"],
  ])("%o (root=%o, home=%o) → %o (%s)", (text, root, home, expected, _why) => {
    expect(
      resolveChatFilePath(text as string, root as string | null, home as string | null),
    ).toEqual(expected);
  });

  it("expands a root-user home ('/') without doubling the slash", () => {
    // home "/" + "/ws/foo.md" must not become "//ws/foo.md" (which wouldn't
    // match root "/ws"). Guards the trailing-slash strip on home expansion.
    expect(resolveChatFilePath("~/ws/foo.md", "/ws", "/")).toEqual(abs("foo.md"));
  });
});

function dirEntry(path: string, type: "file" | "directory" = "file") {
  return {
    id: path,
    name: path.split("/").pop(),
    path,
    type,
    bytes: type === "file" ? 5 : null,
    modified_at: 1,
  };
}

/** A listing the workspace API answers with, in its REST-shaped entries. */
function apiListing(paths: string[], hasMore = false) {
  return {
    data: paths.map((path) => ({ ...dirEntry(path), name: path.split("/").pop() ?? path })),
    hasMore,
  };
}

function FileExistsProbe({
  id,
  path,
  trusted = false,
  onResult,
}: {
  id: string | undefined;
  path: string | null;
  trusted?: boolean;
  onResult: (exists: boolean) => void;
}) {
  // Report from an effect, not during render: invoking onResult mid-render is
  // a side effect that double-fires under StrictMode and risks flaky probes.
  const { exists } = useWorkspaceFileExists(id, path, trusted);
  useEffect(() => {
    onResult(exists);
  }, [exists, onResult]);
  return null;
}

function FileExistenceProbe({
  id,
  path,
  trusted = false,
  onResult,
}: {
  id: string | undefined;
  path: string | null;
  trusted?: boolean;
  onResult: (result: { exists: boolean; settled: boolean }) => void;
}) {
  const result = useWorkspaceFileExists(id, path, trusted);
  useEffect(() => {
    onResult({ exists: result.exists, settled: result.settled });
  }, [result, onResult]);
  return null;
}

describe("fetchWorkspaceFileExists", () => {
  const online: WorkspaceAvailability = { serveable: true, runnerOnline: true };
  const offline: WorkspaceAvailability = { serveable: undefined, runnerOnline: false };

  it("answers from the listing a chat check already made, and only for files", async () => {
    onlineMock.mockReturnValue(true);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        object: "list",
        data: [dirEntry("docs/a.md"), dirEntry("docs/drafts", "directory")],
        has_more: false,
      }),
    );
    const { result } = renderHook(() => useWorkspaceFileExists("conv_1", "docs/a.md"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.settled).toBe(true));

    expect(await fetchWorkspaceFileExists(client, "conv_1", "docs/a.md", online)).toBe(true);
    expect(await fetchWorkspaceFileExists(client, "conv_1", "docs/drafts", online)).toBe(false);
    expect(await fetchWorkspaceFileExists(client, "conv_1", "docs/gone.md", online)).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("reuses an unavailable runner's answer until the runner is back", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const runnerUnavailable = () => jsonResponse({ error: { code: "runner_unavailable" } }, 503);
    fetchMock
      .mockResolvedValueOnce(runnerUnavailable())
      .mockResolvedValueOnce(
        jsonResponse({ object: "list", data: [dirEntry("docs/a.md")], has_more: false }),
      )
      .mockResolvedValueOnce(runnerUnavailable());
    const check = (availability: WorkspaceAvailability) =>
      fetchWorkspaceFileExists(client, "conv_1", "docs/a.md", availability);

    expect(await check(offline)).toBe(false);
    expect(await check(offline)).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(await check(online)).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    // A listing the runner can't refresh keeps the file it found.
    await client.invalidateQueries({ queryKey: ["workspace-dir-listing", "conv_1", "docs"] });
    expect(await check(offline)).toBe(true);
    expect(await check(offline)).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("lists nothing while the workspace can't be served, and reads a failed listing as missing", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    fetchMock.mockResolvedValueOnce(jsonResponse({ error: {} }, 500));
    const unserveable = { serveable: false, runnerOnline: false };

    expect(await fetchWorkspaceFileExists(client, "conv_1", "lib/b.md", unserveable)).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
    await expect(fetchWorkspaceFileExists(client, "conv_1", "lib/b.md", online)).resolves.toBe(
      false,
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("useWorkspaceFileExists", () => {
  beforeEach(() => {
    onlineMock.mockReturnValue(true);
  });

  it("checks the parent through the workspace API, leaving a miss open when it has more", async () => {
    vi.mocked(listDirectoryViaWorkspaceApi).mockResolvedValueOnce(
      apiListing(["docs/target.md"], true),
    );
    const found: { exists: boolean; settled: boolean }[] = [];
    const missing: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe id="conv_api" path="docs/target.md" onResult={(r) => found.push(r)} />
        <FileExistenceProbe id="conv_api" path="docs/unseen.md" onResult={(r) => missing.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(found.at(-1)).toEqual({ exists: true, settled: true }));
    expect(missing.at(-1)).toEqual({ exists: false, settled: false });
    expect(listDirectoryViaWorkspaceApi).toHaveBeenCalledWith(
      "conv_api",
      "docs",
      10_000,
      undefined,
      {
        hideIgnored: false,
      },
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("keeps a verified file through unavailable answers, until a completed listing drops it", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const listing = (paths: string[]) =>
      jsonResponse({ object: "list", data: paths.map((path) => dirEntry(path)), has_more: false });
    const relist = () =>
      act(() => client.refetchQueries({ queryKey: ["workspace-dir-listing", "conv_1"] }));
    fetchMock.mockResolvedValueOnce(listing(["docs/a.md"]));
    const { result, rerender } = renderHook(
      () => ({
        cited: useWorkspaceFileExists("conv_1", "docs/a.md"),
        sibling: useWorkspaceFileExists("conv_1", "docs/gone.md"),
      }),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current.cited).toMatchObject({ exists: true, settled: true }),
    );
    expect(result.current.sibling).toMatchObject({ exists: false, settled: true });

    fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await relist();
    expect(result.current.cited.exists).toBe(true);
    fetchMock.mockResolvedValueOnce(jsonResponse({ error: { code: "runner_unavailable" } }, 503));
    await relist();
    // The kept listing no longer proves a miss absent.
    await waitFor(() =>
      expect(result.current.sibling).toMatchObject({ exists: false, settled: false }),
    );
    expect(result.current.cited).toMatchObject({ exists: true, settled: true });
    // A host known down disables the check, which leaves the answer standing.
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(false);
    rerender();
    expect(result.current.cited.exists).toBe(true);
    // With the runner still away the kept listing stays fresh, so the host's return re-lists nothing.
    hostOnlineMock.mockReturnValue(true);
    rerender();
    await act(async () => {});
    expect(fetchMock).toHaveBeenCalledTimes(3);
    hostOnlineMock.mockReturnValue(false);
    rerender();

    // The kept listing isn't fresh once the runner is back, so the check re-lists at once.
    fetchMock.mockResolvedValueOnce(listing(["docs/b.md"]));
    onlineMock.mockReturnValue(true);
    rerender();
    await waitFor(() =>
      expect(result.current.cited).toMatchObject({ exists: false, settled: true }),
    );
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });

  it("lists the parent directory and reports an existing file as present", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [dirEntry("projects/out/foo.md"), dirEntry("projects/out/bar.md")],
        has_more: false,
      }),
    );
    const results: boolean[] = [];
    render(
      <Wrap>
        <FileExistsProbe id="conv_1" path="projects/out/foo.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    // Resolves true once the parent listing arrives.
    await waitFor(() => expect(results.at(-1)).toBe(true));
    // Existence is checked via the PARENT directory listing, not a content
    // read or a recursive /search walk.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toContain(
      "/resources/environments/default/filesystem/projects/out?",
    );
  });

  it("finds a file on a later page of a large parent directory", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({
          object: "list",
          data: [dirEntry("docs/first.md")],
          last_id: "docs/first.md",
          has_more: true,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          object: "list",
          data: [dirEntry("docs/target.md")],
          last_id: "docs/target.md",
          has_more: false,
        }),
      );
    const results: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe id="conv_1" path="docs/target.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(results.at(-1)).toEqual({ exists: true, settled: true }));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toContain("after=docs%2Ffirst.md");
  });

  it.each(["HTTP 500", "malformed JSON"])(
    "keeps confirmed files when a later page fails with %s",
    async (failure) => {
      const failedPage =
        failure === "HTTP 500"
          ? jsonResponse({ error: {} }, 500)
          : Object.assign(jsonResponse({}), {
              json: async () => {
                throw new SyntaxError("Invalid JSON");
              },
            });
      fetchMock
        .mockResolvedValueOnce(
          jsonResponse({
            object: "list",
            data: [dirEntry("docs/target.md")],
            last_id: "docs/target.md",
            has_more: true,
          }),
        )
        .mockResolvedValueOnce(failedPage);
      const found: { exists: boolean; settled: boolean }[] = [];
      const missing: { exists: boolean; settled: boolean }[] = [];
      render(
        <Wrap>
          <FileExistenceProbe id="conv_1" path="docs/target.md" onResult={(r) => found.push(r)} />
          <FileExistenceProbe id="conv_1" path="docs/unseen.md" onResult={(r) => missing.push(r)} />
        </Wrap>,
      );

      await waitFor(() => expect(found.at(-1)).toEqual({ exists: true, settled: true }));
      expect(missing.at(-1)).toEqual({ exists: false, settled: false });
      expect(fetchMock).toHaveBeenCalledTimes(2);
    },
  );

  it("leaves absence unverified after scanning 10,000 entries", async () => {
    let pageIndex = 0;
    fetchMock.mockImplementation(() => {
      const index = pageIndex++;
      const data = Array.from({ length: 1000 }, (_, i) =>
        dirEntry(`docs/${String(index * 1000 + i).padStart(5, "0")}.md`),
      );
      return Promise.resolve(
        jsonResponse({ object: "list", data, last_id: data.at(-1)?.id, has_more: true }),
      );
    });
    const results: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe id="conv_1" path="docs/target.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(10));
    await flushMicrotasks();
    expect(results.at(-1)).toEqual({ exists: false, settled: false });
  });

  it("reports false when the file is absent from the parent listing", async () => {
    // Sibling exists, target does not → must not be treated as present.
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [dirEntry("projects/out/other.md")],
        has_more: false,
      }),
    );
    const results: boolean[] = [];
    render(
      <Wrap>
        <FileExistsProbe
          id="conv_1"
          path="projects/out/missing.md"
          onResult={(r) => results.push(r)}
        />
      </Wrap>,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await flushMicrotasks();
    // The listing was actually consulted (parent dir, not a content read) —
    // proves the false result comes from a resolved-but-no-match query, not
    // from the query never running.
    expect(fetchMock.mock.calls[0][0]).toContain("/filesystem/projects/out?");
    // Never flips true — the basename isn't in the listing.
    expect(results.length).toBeGreaterThan(0);
    expect(results).not.toContain(true);
    expect(results.at(-1)).toBe(false);
  });

  it("reports a listed folder as a directory, not as a verified-absent file", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [
          dirEntry("experimental/data/mobile-touch-targets", "directory"),
          dirEntry("experimental/data/notes.md"),
        ],
        has_more: false,
      }),
    );
    const { result } = renderHook(
      () => useWorkspaceFileExists("conv_1", "experimental/data/mobile-touch-targets", true),
      { wrapper: Wrap },
    );

    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current).toEqual({ exists: false, isDirectory: true, settled: true });
    expect(fetchMock.mock.calls[0][0]).toContain("/filesystem/experimental/data?");
  });

  it("reports false (and 404-tolerant) when the parent directory is missing", async () => {
    // 404 = directory/env absent. fetchDirEntriesTolerant swallows it as an
    // empty listing rather than throwing, so existence is simply false.
    fetchMock.mockResolvedValue(jsonResponse({ error: {} }, 404));
    const results: boolean[] = [];
    render(
      <Wrap>
        <FileExistsProbe id="conv_1" path="ghost/dir/file.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await flushMicrotasks();
    expect(results.length).toBeGreaterThan(0);
    expect(results).not.toContain(true);
    expect(results.at(-1)).toBe(false);
  });

  it("reports false without retrying when the runner is offline", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ error: { code: "runner_unavailable" } }, 503));
    const results: boolean[] = [];
    render(
      <Wrap>
        <FileExistsProbe id="conv_1" path="projects/out/foo.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await flushMicrotasks();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(results).not.toContain(true);
    expect(results.at(-1)).toBe(false);
  });

  it("checks a trusted root-level basename against the workspace root listing", async () => {
    // A path resolved from an absolute/"~" form can be a bare basename
    // ("foo.md", no slash) that looksLikeWorkspaceFilePath rejects. With
    // trusted=true it's checked anyway, listing the ROOT via bare /filesystem
    // (parent dir is "").
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [dirEntry("foo.md"), dirEntry("README.md")],
        has_more: false,
      }),
    );
    const results: boolean[] = [];
    render(
      <Wrap>
        <FileExistsProbe id="conv_1" path="foo.md" trusted onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    // Resolves true once the root listing arrives — proves the trusted bypass
    // and the root-level ("" parent) endpoint both work.
    await waitFor(() => expect(results.at(-1)).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // Bare /filesystem (no /<dir> suffix) is the workspace root listing.
    expect(fetchMock.mock.calls[0][0]).toContain("/environments/default/filesystem?");
  });

  it("does not check an untrusted bare basename (heuristic still gates)", async () => {
    // Without trusted=true, a slashless string fails looksLikeWorkspaceFilePath
    // → no listing fires. Guards against the trusted bypass leaking to the
    // default path and linkifying every bare word.
    fetchMock.mockResolvedValue(jsonResponse({ object: "list", data: [] }));
    const results: boolean[] = [];
    render(
      <Wrap>
        <FileExistsProbe id="conv_1" path="foo.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await flushMicrotasks();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(results.at(-1)).toBe(false);
  });

  it("does not fetch for null or non-path candidates", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ object: "list", data: [] }));
    const results: boolean[] = [];
    render(
      <Wrap>
        <FileExistsProbe id="conv_1" path={null} onResult={(r) => results.push(r)} />
        <FileExistsProbe id="conv_1" path="git status" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await flushMicrotasks();
    // Neither a null path nor a non-path-shaped string triggers a listing.
    expect(fetchMock).not.toHaveBeenCalled();
    expect(results.length).toBeGreaterThan(0);
    expect(results).not.toContain(true);
    expect(results.at(-1)).toBe(false);
  });

  it("checks a host-absolute path against its absolute parent via base=host", async () => {
    // A trusted outside-workspace path ("/etc/hosts") lists its absolute
    // parent through the slash-merge-safe wire form: slashless segment plus
    // base=host, never a leading %2F a proxy would collapse. Entries of an
    // absolute listing echo back base-relative names (the real wire shape);
    // the fetch re-attaches the listed dir so the comparison matches.
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        base: "/etc",
        data: [dirEntry("hosts"), dirEntry("ssl", "directory")],
        has_more: false,
      }),
    );
    const results: boolean[] = [];
    render(
      <Wrap>
        <FileExistsProbe id="conv_1" path="/etc/hosts" trusted onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(results.at(-1)).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const url = fetchMock.mock.calls[0][0] as string;
    expect(url).toContain("/environments/default/filesystem/etc?");
    expect(url).toContain("base=host");
    expect(url).not.toContain("%2F");
  });

  it("reports false (and 403-tolerant) when an absolute parent is out of reach", async () => {
    // 403 = outside a confined session's grants, or below the owner level
    // absolute browsing requires. For linkification that reads as "no such
    // openable file", not an error to surface.
    fetchMock.mockResolvedValue(jsonResponse({ error: {} }, 403));
    const results: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe
          id="conv_1"
          path="/root/secret.txt"
          trusted
          onResult={(r) => results.push(r)}
        />
      </Wrap>,
    );

    await waitFor(() => expect(results.at(-1)?.settled).toBe(true));
    // Settles as a definitive "absent" (success with no entries), not an error.
    expect(results.at(-1)).toEqual({ exists: false, settled: true });
  });

  it("stays unsettled while the listing is in flight, then settles", async () => {
    // "settled" is what lets a renderer distinguish "definitively absent"
    // (give feedback) from "not verified yet" (stay inert).
    let release: (value: Response) => void = () => {};
    fetchMock.mockReturnValue(
      new Promise<Response>((resolve) => {
        release = resolve;
      }),
    );
    const results: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe id="conv_1" path="docs/notes.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(results.at(-1)).toEqual({ exists: false, settled: false });

    release(
      jsonResponse({
        object: "list",
        data: [dirEntry("docs/notes.md")],
        has_more: false,
      }),
    );
    await waitFor(() => expect(results.at(-1)).toEqual({ exists: true, settled: true }));
  });

  it("never settles a check it skipped (bare basename, untrusted)", async () => {
    // Not path-shaped and not trusted → no listing ever runs. Skipped means
    // "unknown", not "verified absent": reporting it settled turned real
    // root-level files cited by bare basename (README.md, Makefile) into
    // dead links with a false "not found" toast.
    const results: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe id="conv_1" path="README.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await flushMicrotasks();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(results.at(-1)).toEqual({ exists: false, settled: false });
  });

  it("does not settle a miss on a truncated (has_more) listing", async () => {
    // The parent page was cut off at the listing limit, so a file missing
    // from it may simply live past the limit — absence is unproven and the
    // link must stay inert rather than toast a false "not found".
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [dirEntry("docs/other.md")],
        has_more: true,
      }),
    );
    const results: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe id="conv_1" path="docs/notes.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await flushMicrotasks();
    expect(results.at(-1)).toEqual({ exists: false, settled: false });
  });

  it("settles a hit even on a truncated listing", async () => {
    // Truncation only leaves absence open; a file present on the page is
    // affirmatively confirmed regardless of what fell past the limit.
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [dirEntry("docs/notes.md")],
        has_more: true,
      }),
    );
    const results: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe id="conv_1" path="docs/notes.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(results.at(-1)).toEqual({ exists: true, settled: true }));
  });

  it("does not settle on a listing error", async () => {
    // Only a listing that actually completed proves absence; a transient 500
    // (or gateway/network failure) leaves the answer open rather than
    // declaring an otherwise-openable file dead.
    fetchMock.mockResolvedValue(jsonResponse({ error: {} }, 500));
    const results: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe id="conv_1" path="docs/notes.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await flushMicrotasks();
    expect(results.at(-1)).toEqual({ exists: false, settled: false });
  });

  it("does not settle while the runner is unavailable", async () => {
    // runner_unavailable 503 answers "couldn't check right now", not "the
    // directory is empty" — a parked runner must not verify absence.
    fetchMock.mockResolvedValue(jsonResponse({ error: { code: "runner_unavailable" } }, 503));
    const results: { exists: boolean; settled: boolean }[] = [];
    render(
      <Wrap>
        <FileExistenceProbe id="conv_1" path="docs/notes.md" onResult={(r) => results.push(r)} />
      </Wrap>,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await flushMicrotasks();
    expect(results.at(-1)).toEqual({ exists: false, settled: false });
  });
});

describe("shouldRetryRunnerOffline", () => {
  it("retries a still-connecting runner up to the cap, then stops", () => {
    // A new session whose runner is still booting answers RunnerOfflineError
    // (the app's runner_unavailable 503). ~2 minutes of backoff must outlast
    // a cold boot; beyond the cap the runner is genuinely offline and the
    // reconnect hint should show instead of retrying forever.
    const err = new RunnerOfflineError();
    expect(shouldRetryRunnerOffline(1, err)).toBe(true);
    expect(shouldRetryRunnerOffline(MAX_RUNNER_OFFLINE_RETRIES, err)).toBe(true);
    expect(shouldRetryRunnerOffline(MAX_RUNNER_OFFLINE_RETRIES + 1, err)).toBe(false);
  });

  it("fails fast on any non-runner-offline error", () => {
    // A generic failure (500, parse error, transport) is a real answer, not
    // a not-ready signal — retrying would only delay surfacing it.
    expect(shouldRetryRunnerOffline(1, new Error("boom"))).toBe(false);
  });
});

describe("runnerOfflineRetryDelay", () => {
  it("doubles per attempt then caps at 15s", () => {
    // Climbs (so a flapping runner isn't hammered) and caps (so late retries
    // stay responsive once the runner is nearly up).
    expect(runnerOfflineRetryDelay(0)).toBe(1000);
    expect(runnerOfflineRetryDelay(1)).toBe(2000);
    expect(runnerOfflineRetryDelay(2)).toBe(4000);
    expect(runnerOfflineRetryDelay(3)).toBe(8000);
    expect(runnerOfflineRetryDelay(4)).toBe(15_000);
    expect(runnerOfflineRetryDelay(10)).toBe(15_000);
  });
});

describe("runner-offline retry liveness gate", () => {
  function renderEnvironment(id: string) {
    const qc = new QueryClient({ defaultOptions: { queries: { staleTime: 0 } } });
    return render(
      <QueryClientProvider client={qc}>
        <EnvironmentProbe id={id} />
      </QueryClientProvider>,
    );
  }

  it("does not retry a 503 from a stale-online runner", async () => {
    vi.useFakeTimers();
    onlineMock.mockReturnValue(true);
    fetchMock.mockResolvedValue(jsonResponse({ error: { code: "runner_unavailable" } }, 503));

    renderEnvironment("conv_stuck");
    await vi.advanceTimersByTimeAsync(130_000);

    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("does not retry a 503 for an old session with unknown liveness", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-06-23T00:00:00Z"));
    onlineMock.mockReturnValue(undefined);
    stubSession({ createdAtSecondsAgo: 3600 });
    fetchMock.mockResolvedValue(jsonResponse({ error: { code: "runner_unavailable" } }, 503));

    renderEnvironment("conv_old");
    await vi.advanceTimersByTimeAsync(130_000);

    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["is offline", 503, { code: "runner_unavailable" }],
    ["isn't bound yet", 409, UNBOUND_RUNNER_ERROR],
  ])("retries while a fresh session is cold-booting (runner %s)", async (_case, status, error) => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-06-23T00:00:00Z"));
    onlineMock.mockReturnValue(undefined);
    stubSession({ createdAtSecondsAgo: 1 });
    fetchMock.mockResolvedValue(jsonResponse({ error }, status));

    renderEnvironment("conv_fresh");
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1_200);

    expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("retries while the session snapshot is loading", async () => {
    vi.useFakeTimers();
    onlineMock.mockReturnValue(undefined);
    sessionMock.mockReturnValue({ session: null, isLoading: true, error: null });
    fetchMock.mockResolvedValue(jsonResponse({ error: { code: "runner_unavailable" } }, 503));

    renderEnvironment("conv_loading");
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1_200);

    expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("retries while an active turn relaunches an offline runner", async () => {
    vi.useFakeTimers();
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(true);
    stubSession({ createdAtSecondsAgo: 3600 });
    stubChatStore("conv_relaunch", "running");
    fetchMock.mockResolvedValue(jsonResponse({ error: { code: "runner_unavailable" } }, 503));

    renderEnvironment("conv_relaunch");
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1_200);

    expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("stops retrying once the loaded snapshot shows the sandbox asleep", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-06-23T00:00:00Z"));
    // Page load: the first 503 lands while the snapshot is still loading.
    onlineMock.mockReturnValue(undefined);
    sessionMock.mockReturnValue({ session: null, isLoading: true, error: null });
    fetchMock.mockResolvedValue(jsonResponse({ error: { code: "runner_unavailable" } }, 503));
    const qc = new QueryClient({ defaultOptions: { queries: { staleTime: 0 } } });
    const tree = () => (
      <QueryClientProvider client={qc}>
        <EnvironmentProbe id="conv_asleep" />
      </QueryClientProvider>
    );

    const view = render(tree());
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // The snapshot lands: an idle-stopped managed sandbox with both tunnels down.
    sessionMock.mockReturnValue({
      session: {
        hostId: "host_1",
        hostResumable: true,
        permissionLevel: null,
        createdAt: Math.floor(Date.now() / 1000) - 3600,
      } as Session,
      isLoading: false,
      error: null,
    });
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(false);
    view.rerender(tree());
    await vi.advanceTimersByTimeAsync(130_000);

    // The retry already scheduled at the first failure still runs; none after it.
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("useCancelUnserveableWorkspaceReads", () => {
  const offline503 = () => jsonResponse({ error: { code: "runner_unavailable" } }, 503);

  /** A cold load: the first read 503s while the snapshot loads, then the tree remounts. */
  async function coldLoadThenRemount(probe: (id: string) => ReactNode) {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-06-23T00:00:00Z"));
    onlineMock.mockReturnValue(undefined);
    hostOnlineMock.mockReturnValue(undefined);
    sessionMock.mockReturnValue({ session: null, isLoading: true, error: null });
    fetchMock.mockImplementation(async () => offline503());
    const qc = new QueryClient({ defaultOptions: { queries: { staleTime: 0 } } });
    const first = render(
      <QueryClientProvider client={qc}>{probe("conv_cold")}</QueryClientProvider>,
    );
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // The snapshot lands and the shell swaps in fresh instances of the same hooks,
    // before liveness has answered: the new observers resume the old retry chain.
    stubSession({ createdAtSecondsAgo: 3600 });
    first.unmount();
    const tree = () => <QueryClientProvider client={qc}>{probe("conv_cold")}</QueryClientProvider>;
    const second = render(tree());
    await vi.advanceTimersByTimeAsync(0);
    // Then liveness says neither the runner nor its host is there.
    onlineMock.mockReturnValue(false);
    hostOnlineMock.mockReturnValue(false);
    second.rerender(tree());
    return { qc, second };
  }

  it("ends a cold load's retry chain once nothing can serve the workspace", async () => {
    const { qc, second } = await coldLoadThenRemount((id) => (
      <CancellingEnvironmentProbe id={id} />
    ));
    await vi.advanceTimersByTimeAsync(130_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // The host comes back: the gate opens and the environment is read once.
    fetchMock.mockImplementation(async () => environmentResponse());
    hostOnlineMock.mockReturnValue(true);
    second.rerender(
      <QueryClientProvider client={qc}>
        <CancellingEnvironmentProbe id="conv_cold" />
      </QueryClientProvider>,
    );
    await vi.advanceTimersByTimeAsync(5_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("leaves reads alone while liveness is unknown", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-06-23T00:00:00Z"));
    onlineMock.mockReturnValue(undefined);
    sessionMock.mockReturnValue({ session: null, isLoading: true, error: null });
    fetchMock.mockImplementation(async () => offline503());
    const qc = new QueryClient({ defaultOptions: { queries: { staleTime: 0 } } });
    render(
      <QueryClientProvider client={qc}>
        <CancellingEnvironmentProbe id="conv_unknown" />
      </QueryClientProvider>,
    );
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(1_200);
    expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(2);
  });
});

describe("browse-location listings normalize to paths relative to the location", () => {
  // The runner answers the two wire forms with DIFFERENT path shapes: a
  // relative location is echoed back as a prefix on every entry, an absolute
  // one is not. The panel picks the wire form on authorization grounds, so it
  // must not also inherit a shape change -- an un-stripped prefix renders the
  // browsed folder as an extra level inside its own tree.
  function entries(...paths: string[]): Response {
    return jsonResponse({
      object: "list",
      data: paths.map((path) => ({
        id: path,
        name: path.split("/").pop(),
        path,
        type: "file",
        bytes: 1,
        modified_at: null,
      })),
      has_more: false,
    });
  }

  beforeEach(() => {
    onlineMock.mockReturnValue(true);
  });

  it("strips the echoed prefix a relative location comes back with", async () => {
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(entries("reports/summary.md", "reports/q3.csv"));
    const onPaths = vi.fn();

    render(
      <Wrap>
        <AllFilesPathsProbe id="conv_rel" location="reports" onPaths={onPaths} />
      </Wrap>,
    );
    await waitFor(() => expect(onPaths).toHaveBeenCalled());

    expect(onPaths).toHaveBeenLastCalledWith(["summary.md", "q3.csv"]);
  });

  it("strips the echoed prefix from a workspace API listing too", async () => {
    fetchMock.mockResolvedValueOnce(environmentResponse());
    vi.mocked(listDirectoryViaWorkspaceApi).mockResolvedValueOnce(
      apiListing(["reports/summary.md", "reports/q3.csv"]),
    );
    const onPaths = vi.fn();

    render(
      <Wrap>
        <AllFilesPathsProbe id="conv_rel_api" location="reports" onPaths={onPaths} />
      </Wrap>,
    );
    await waitFor(() => expect(onPaths).toHaveBeenCalled());

    expect(onPaths).toHaveBeenLastCalledWith(["summary.md", "q3.csv"]);
    expect(listDirectoryViaWorkspaceApi).toHaveBeenCalledWith(
      "conv_rel_api",
      "reports",
      LISTING_ENTRY_LIMIT,
      // The query's own signal, so closing the folder stops its pages.
      expect.any(AbortSignal),
      {
        hideIgnored: false,
      },
    );
  });

  it("leaves an absolute location's already-bare paths alone", async () => {
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(entries("summary.md"));
    const onPaths = vi.fn();

    render(
      <Wrap>
        <AllFilesPathsProbe id="conv_abs" location="/elsewhere/reports" onPaths={onPaths} />
      </Wrap>,
    );
    await waitFor(() => expect(onPaths).toHaveBeenCalled());

    expect(onPaths).toHaveBeenLastCalledWith(["summary.md"]);
    expect(listDirectoryViaWorkspaceApi).not.toHaveBeenCalled();
  });

  it.each([
    ["reports", "REST", "reports/quarterly/"],
    ["/elsewhere/reports", "REST", ""],
    ["reports", "the workspace API", "reports/quarterly/"],
  ])(
    "roots a lazily-expanded directory's children and chain ends under it (%s, through %s)",
    async (location, route, wirePrefix) => {
      // Children address themselves relative to the tree's root, not to the directory that
      // was listed; a relative location echoes the whole target, an absolute one lists bare.
      const listing = [
        { id: "q3.csv", name: "q3.csv", type: "file" as const, bytes: 1, leaf: undefined },
        { id: "2026", name: "2026", type: "directory" as const, bytes: null, leaf: "2026/q3" },
      ].map(({ id, leaf, ...entry }) => ({
        ...entry,
        id: `${wirePrefix}${id}`,
        path: `${wirePrefix}${id}`,
        modified_at: null,
        ...(leaf ? { leaf_directory_path: `${wirePrefix}${leaf}` } : {}),
      }));
      if (route === "REST") {
        fetchMock.mockResolvedValueOnce(
          jsonResponse({ object: "list", data: listing, has_more: false }),
        );
      } else {
        vi.mocked(listDirectoryViaWorkspaceApi).mockResolvedValueOnce({
          data: listing,
          hasMore: false,
        });
      }

      const { result } = renderHook(
        () => useWorkspaceDirectory("conv_dir", "quarterly", location),
        { wrapper: Wrap },
      );

      await waitFor(() => expect(result.current.data).toBeDefined());
      expect(result.current.data?.map((file) => [file.path, file.leaf_directory_path])).toEqual([
        ["quarterly/q3.csv", undefined],
        ["quarterly/2026", "quarterly/2026/q3"],
      ]);
    },
  );
});

describe("browse-location wire form (survives a slash-merging proxy)", () => {
  // The absolute/relative distinction must NOT ride on a leading "%2F" in the
  // path: that decodes to a "//" which reverse proxies (the Databricks Apps
  // front door) merge to a single "/", turning an absolute path into a
  // workspace-relative one. Paths go out with literal slashes and no leading
  // "%2F"; the base is named out of band via `?base=host`.
  describe("browseLocationSegment", () => {
    it.each([
      ["", "", "root is empty"],
      ["/", "", "filesystem root is empty (base names it)"],
      ["src/app.ts", "src/app.ts", "relative path is bare"],
      ["/Users/me", "Users/me", "absolute path drops its leading slash"],
      ["/a/b/c", "a/b/c", "deep absolute path drops only the leading slash"],
      ["/my docs/f", "my%20docs/f", "segments are still percent-encoded"],
    ])("%s -> %s (%s)", (location, expected) => {
      const seg = browseLocationSegment(location);
      expect(seg, expected).toBe(expected);
      expect(seg.includes("%2F"), "no %2F leading marker").toBe(false);
    });
  });

  describe("finderQueryPrefix", () => {
    it("starts within a workspace folder, and empty at the root or outside the workspace", () => {
      expect(finderQueryPrefix("")).toBe("");
      expect(finderQueryPrefix("src")).toBe("src/");
      expect(finderQueryPrefix("src/shell/")).toBe("src/shell/");
      // A POSIX folder may end in a literal backslash, which stays part of its name.
      expect(finderQueryPrefix("src\\")).toBe("src\\/");
      expect(finderQueryPrefix("/etc")).toBe("");
      expect(finderQueryPrefix("C:\\Users")).toBe("");
      expect(finderQueryPrefix("c:/Users")).toBe("");
    });
  });

  describe("browseLocationBase", () => {
    it.each([
      ["", null],
      ["src/app.ts", null],
      ["/", "host"],
      ["/Users/me", "host"],
    ])("%s -> %s", (location, expected) => {
      expect(browseLocationBase(location)).toBe(expected);
    });
  });

  it("requests an absolute location with a bare path plus base=host", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(jsonResponse({ object: "list", data: [], has_more: false }));

    render(
      <Wrap>
        <AllFilesProbeAt id="conv_abs_url" location="/Users/me/reports" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    const url = String(fetchMock.mock.calls[1][0]);
    expect(url).toContain("/filesystem/Users/me/reports?");
    expect(url).toContain("base=host");
    expect(url.includes("%2F"), "no %2F in the absolute request").toBe(false);
  });

  it("requests a workspace-relative location with no base param", async () => {
    onlineMock.mockReturnValue(true);
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValueOnce(jsonResponse({ object: "list", data: [], has_more: false }));

    render(
      <Wrap>
        <AllFilesProbeAt id="conv_rel_url" location="src/inner" />
      </Wrap>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    const url = String(fetchMock.mock.calls[1][0]);
    expect(url).toContain("/filesystem/src/inner?");
    expect(url).not.toContain("base=");
  });
});

it.each([false, true])("gates background workspace activity on grid flag %s", (enabled) => {
  stubChatStore(null, "idle");
  const entry = conversationRegistry.acquire("grid-session");
  const view = renderHook(() => useSessionActive("grid-session"), {
    wrapper: ({ children }) => (
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { grid_sessions_display_ui: enabled } }}
      >
        {children}
      </CapabilitiesProvider>
    ),
  });
  expect(view.result.current).toBe(false);
  act(() => entry.setState({ sessionStatus: "running" }));
  expect(view.result.current).toBe(enabled);
  act(() => entry.setState({ sessionStatus: "idle" }));
  expect(view.result.current).toBe(false);
  view.unmount();
  conversationRegistry.clear();
});

it.each([false, true])("scopes activity renders to its session with grid flag %s", (enabled) => {
  interface ActivityState {
    conversationId: string | null;
    sessionStatus: StubStatus | null;
  }
  const store = create<ActivityState>(() => ({
    conversationId: "other-session",
    sessionStatus: "idle",
  }));
  chatStoreMock.mockImplementation((selector: unknown) =>
    store(selector as (state: ActivityState) => unknown),
  );
  const entry = conversationRegistry.acquire("row-session");
  const renders = vi.fn();
  const view = renderHook(
    ({ id }: { id: string | undefined }) => {
      const active = useSessionActive(id);
      renders();
      return active;
    },
    {
      initialProps: { id: "row-session" as string | undefined },
      wrapper: ({ children }) => (
        <CapabilitiesProvider
          info={{ ...FALLBACK_SERVER_INFO, features: { grid_sessions_display_ui: enabled } }}
        >
          {children}
        </CapabilitiesProvider>
      ),
    },
  );
  expect(view.result.current).toBe(false);
  renders.mockClear();
  act(() => store.setState({ conversationId: "another-session", sessionStatus: "running" }));
  act(() => store.setState({ sessionStatus: "waiting" }));
  expect(renders).not.toHaveBeenCalled();
  expect(view.result.current).toBe(false);

  act(() => store.setState({ conversationId: "row-session", sessionStatus: "running" }));
  expect(view.result.current).toBe(true);
  renders.mockClear();
  act(() => store.setState({ sessionStatus: "waiting" }));
  expect(view.result.current).toBe(true);
  expect(renders).not.toHaveBeenCalled();
  act(() => store.setState({ sessionStatus: null }));
  expect(view.result.current).toBe(false);
  act(() => entry.setState({ sessionStatus: "running" }));
  expect(view.result.current).toBe(false);
  act(() => store.setState({ conversationId: "another-session" }));
  expect(view.result.current).toBe(enabled);
  view.rerender({ id: undefined });
  expect(view.result.current).toBe(false);
  renders.mockClear();
  act(() => store.setState({ conversationId: "other-session", sessionStatus: "running" }));
  expect(renders).not.toHaveBeenCalled();
  view.unmount();
  conversationRegistry.clear();
});

describe("useTrailingInvalidate", () => {
  it("runs an invalidate function once when the session goes idle, or invalidates a key prefix", () => {
    const queryClient = new QueryClient();
    const invalidateQueries = vi.spyOn(queryClient, "invalidateQueries");
    const invalidate = vi.fn();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    type Target = string | ((client: QueryClient, conversationId: string) => void);
    const { rerender } = renderHook(
      ({ active, target }: { active: boolean; target: Target }) =>
        useTrailingInvalidate("conv-1", active, target),
      { wrapper, initialProps: { active: true, target: invalidate as Target } },
    );
    rerender({ active: false, target: invalidate });
    expect(invalidate).toHaveBeenCalledExactlyOnceWith(queryClient, "conv-1");
    rerender({ active: true, target: "workspace-changed-files" });
    rerender({ active: false, target: "workspace-changed-files" });
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["workspace-changed-files", "conv-1"],
    });
    expect(invalidate).toHaveBeenCalledTimes(1);
  });
});

it("skips re-rendering for a grid session's streamed frames", () => {
  stubChatStore(null, "idle");
  const entry = conversationRegistry.acquire("grid-session");
  let renders = 0;
  const view = renderHook(
    () => {
      renders += 1;
      return useSessionActive("grid-session");
    },
    {
      wrapper: ({ children }) => (
        <CapabilitiesProvider
          info={{ ...FALLBACK_SERVER_INFO, features: { grid_sessions_display_ui: true } }}
        >
          {children}
        </CapabilitiesProvider>
      ),
    },
  );
  act(() => entry.setState({ sessionStatus: "running" }));
  expect(view.result.current).toBe(true);
  const before = renders;
  act(() => entry.setState({ blocks: [] }));
  act(() => entry.setState({ blocks: [] }));
  expect(renders).toBe(before);
  expect(view.result.current).toBe(true);
  view.unmount();
  conversationRegistry.clear();
});

describe("useSessionActive status sources with grids on", () => {
  function GridOn({ children }: { children: ReactNode }) {
    return (
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { grid_sessions_display_ui: true } }}
      >
        {children}
      </CapabilitiesProvider>
    );
  }

  // Clear on both sides: a failing test elsewhere in this file can leave entries behind.
  beforeEach(() => conversationRegistry.clear());
  afterEach(() => conversationRegistry.clear());

  it("maps each of a grid session's statuses to active as before", () => {
    stubChatStore("focused-session", "idle");
    const entry = conversationRegistry.acquire("grid-session");
    const view = renderHook(() => useSessionActive("grid-session"), { wrapper: GridOn });
    const seen: boolean[] = [view.result.current];
    for (const sessionStatus of ["waiting", "running", "failed", "waiting", "idle"] as const) {
      act(() => entry.setState({ sessionStatus }));
      seen.push(view.result.current);
    }
    expect(seen).toEqual([false, true, true, false, true, false]);
  });

  it("reads the focused session from the chat store, not its registry entry", () => {
    stubChatStore("focused-session", "idle");
    const entry = conversationRegistry.acquire("focused-session");
    act(() => entry.setState({ sessionStatus: "running" }));
    const idle = renderHook(() => useSessionActive("focused-session"), { wrapper: GridOn });
    expect(idle.result.current).toBe(false);
    idle.unmount();

    stubChatStore("focused-session", "running");
    act(() => entry.setState({ sessionStatus: "idle" }));
    const running = renderHook(() => useSessionActive("focused-session"), { wrapper: GridOn });
    expect(running.result.current).toBe(true);
  });

  it("follows the status of whichever grid session it's given", () => {
    stubChatStore("focused-session", "idle");
    const first = conversationRegistry.acquire("grid-a");
    const second = conversationRegistry.acquire("grid-b");
    act(() => first.setState({ sessionStatus: "running" }));
    const view = renderHook(({ id }: { id: string }) => useSessionActive(id), {
      wrapper: GridOn,
      initialProps: { id: "grid-a" },
    });
    expect(view.result.current).toBe(true);
    view.rerender({ id: "grid-b" });
    expect(view.result.current).toBe(false);
    act(() => second.setState({ sessionStatus: "waiting" }));
    expect(view.result.current).toBe(true);
    // The session it no longer watches can't flip it.
    act(() => first.setState({ sessionStatus: "idle" }));
    act(() => second.setState({ sessionStatus: "idle" }));
    expect(view.result.current).toBe(false);
    act(() => first.setState({ sessionStatus: "running" }));
    expect(view.result.current).toBe(false);
  });

  it("picks up a grid session that goes live after mount on its first change", () => {
    stubChatStore("focused-session", "idle");
    const view = renderHook(() => useSessionActive("late-session"), { wrapper: GridOn });
    expect(view.result.current).toBe(false);
    const entry = conversationRegistry.acquire("late-session");
    act(() => entry.setState({ sessionStatus: "running" }));
    expect(view.result.current).toBe(true);
  });

  it("refetches an unfocused grid session's changed files when its turn ends", async () => {
    onlineMock.mockReturnValue(true);
    stubChatStore("focused-session", "idle");
    const entry = conversationRegistry.acquire("grid-session");
    act(() => entry.setState({ sessionStatus: "running" }));
    fetchMock
      .mockResolvedValueOnce(environmentResponse())
      .mockResolvedValue(changedFilesResponse());
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
    render(
      <QueryClientProvider client={qc}>
        <GridOn>
          <ChangedFilesProbe id="grid-session" />
        </GridOn>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    // Frames that leave the status alone don't refetch.
    act(() => entry.setState({ blocks: [] }));
    await flushMicrotasks();
    expect(fetchMock).toHaveBeenCalledTimes(2);

    act(() => entry.setState({ sessionStatus: "idle" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(fetchMock.mock.calls[2][0]).toBe(
      "/v1/sessions/grid-session/resources/environments/default/changes",
    );
  });
});
