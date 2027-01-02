// Unit tests for useFileDiff: the enable gate (only fires when a session,
// a path, a serveable workspace, and a changed-files match all line up), the
// per-segment path encoding of the diff URL, and the throw-on-non-2xx guard.
//
// The two source hooks are mocked so we exercise the gate and URL builder
// directly without standing up the RunnerHealthProvider or the changed-files
// query. `useWorkspaceServeable` is the runner-OR-host serve gate: the diff
// fires when the runner is online OR (runner offline but) the host can read
// the workspace from disk.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

vi.mock("@/hooks/useWorkspaceChangedFiles", () => ({
  useWorkspaceChangedFiles: vi.fn(),
  useWorkspaceServeable: vi.fn(),
  useWorkspaceEnvironment: vi.fn(),
}));

import {
  useWorkspaceChangedFiles,
  useWorkspaceEnvironment,
  useWorkspaceServeable,
} from "@/hooks/useWorkspaceChangedFiles";
import { fetchFileDiff, fileDiffQueryKey, useFileDiff } from "./useFileDiff";

const serveableMock = vi.mocked(useWorkspaceServeable);
const changedFilesMock = vi.mocked(useWorkspaceChangedFiles);

function mockResponse(body: unknown, init?: { ok?: boolean; status?: number }): Response {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

const fetchMock = vi.fn();

/** Wire the two source hooks: serveable state + changed-files paths. */
function setHooks(opts: {
  serveable?: boolean | undefined;
  changedPaths?: string[] | undefined;
  dataUpdatedAt?: number;
}) {
  serveableMock.mockReturnValue(opts.serveable);
  changedFilesMock.mockReturnValue({
    isSuccess: opts.changedPaths !== undefined,
    dataUpdatedAt: opts.dataUpdatedAt ?? (opts.changedPaths === undefined ? 0 : 1),
    data:
      opts.changedPaths === undefined
        ? undefined
        : { available: true, data: opts.changedPaths.map((path) => ({ path })) },
  } as unknown as ReturnType<typeof useWorkspaceChangedFiles>);
}

beforeEach(() => {
  fetchMock.mockReset();
  serveableMock.mockReset();
  changedFilesMock.mockReset();
  vi.mocked(useWorkspaceEnvironment).mockReturnValue({ data: undefined } as ReturnType<
    typeof useWorkspaceEnvironment
  >);
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function renderDiff(
  conversationId: string | undefined,
  path: string | null,
  options: { requested?: boolean } = {},
  retry: boolean | number = false,
) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry, retryDelay: 0 } } });
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children);
  return renderHook(() => useFileDiff(conversationId, path, options), { wrapper });
}

describe("useFileDiff — enable gate", () => {
  it("refreshes an open diff when the changed-files list succeeds even if its paths are identical", async () => {
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    fetchMock.mockResolvedValue(mockResponse({ path: "a.ts", before: "old", after: "first" }));
    const { result, rerender } = renderDiff("conv_1", "a.ts");
    await waitFor(() => expect(result.current.data?.after).toBe("first"));
    rerender();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    fetchMock.mockResolvedValue(mockResponse({ path: "a.ts", before: "old", after: "second" }));
    setHooks({ serveable: true, changedPaths: ["a.ts"], dataUpdatedAt: 2 });
    rerender();
    await waitFor(() => expect(result.current.data?.after).toBe("second"));
    expect(fetchMock).toHaveBeenCalledTimes(2);

    changedFilesMock.mockReturnValue({
      ...changedFilesMock.mock.results.at(-1)!.value,
      isSuccess: false,
      isError: true,
      dataUpdatedAt: 3,
    });
    rerender();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("does not fetch when conversationId is missing", () => {
    // No session means there is no diff endpoint to call.
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    renderDiff(undefined, "a.ts");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not fetch when path is null", () => {
    // Nothing is selected; firing a request would build a malformed URL.
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    renderDiff("conv_1", null);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not fetch when the workspace is not serveable (runner + host both down)", () => {
    // Neither the runner nor the host can read the workspace, so the query
    // must stay disabled rather than hammer a dead endpoint.
    setHooks({ serveable: false, changedPaths: ["a.ts"] });
    renderDiff("conv_1", "a.ts");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches when the runner is offline but the host can serve the diff", async () => {
    // Serveable is true when the host holds the workspace even with the
    // runner asleep; the before/after diff must still load.
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        object: "session.environment.filesystem.file_diff",
        path: "a.ts",
        before: "old",
        after: "new",
      }),
    );
    const { result } = renderDiff("conv_1", "a.ts");
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("does not fetch when the file is not in the changed-files list", () => {
    // Only created/modified/deleted files have diff data; an unchanged file
    // would 404, so the gate keeps it disabled.
    setHooks({ serveable: true, changedPaths: ["other.ts"] });
    renderDiff("conv_1", "a.ts");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("treats an unresolved changed-files list as not-yet-matched (no fetch)", () => {
    // Before the changed-files query resolves, data is undefined; the gate
    // must wait rather than fetch a diff for a file it can't confirm changed.
    setHooks({ serveable: true, changedPaths: undefined });
    renderDiff("conv_1", "a.ts");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches when session + path + online runner + changed-file match all hold", async () => {
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        object: "session.environment.filesystem.file_diff",
        path: "a.ts",
        before: "old",
        after: "new",
      }),
    );
    const { result } = renderDiff("conv_1", "a.ts");
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toMatchObject({ before: "old", after: "new" });
  });

  it("still fetches when runnerOnline is undefined (unknown, not offline)", async () => {
    // The gate only blocks on an explicit `false`; an unknown (undefined)
    // runner state must not stop the diff, or the panel would stay blank
    // during the brief window before health resolves.
    setHooks({ serveable: undefined, changedPaths: ["a.ts"] });
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        object: "session.environment.filesystem.file_diff",
        path: "a.ts",
        before: null,
        after: "new",
      }),
    );
    const { result } = renderDiff("conv_1", "a.ts");
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("useFileDiff — requested diff before discovery", () => {
  it("fetches a requested diff while the changed-files list is unresolved", async () => {
    setHooks({ serveable: undefined });
    fetchMock.mockResolvedValueOnce(mockResponse({ path: "a.ts", before: null, after: "new" }));
    const { result, rerender } = renderDiff("conv_1", "a.ts", { requested: true });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(1);

    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    rerender();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("reloads a requested diff that failed before the changed-files list first loaded", async () => {
    setHooks({ serveable: true });
    fetchMock.mockResolvedValueOnce(
      mockResponse({ detail: "git status timed out after 30.0s" }, { ok: false, status: 502 }),
    );
    const { result, rerender } = renderDiff("conv_1", "a.ts", { requested: true }, 3);
    await waitFor(() => expect(result.current.isError).toBe(true));

    fetchMock.mockResolvedValueOnce(mockResponse({ path: "a.ts", before: "old", after: "new" }));
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    rerender();
    await waitFor(() => expect(result.current.data?.after).toBe("new"));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it.each([
    { serveable: false, changedPaths: undefined },
    { serveable: true, changedPaths: [] },
    { serveable: true, changedPaths: ["other.ts"] },
  ])("keeps offline and known-unchanged gates: %o", (state) => {
    setHooks(state);
    renderDiff("conv_1", "a.ts", { requested: true });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not request a diff when the workspace environment is known unavailable", () => {
    setHooks({ serveable: true });
    vi.mocked(useWorkspaceEnvironment).mockReturnValue({
      data: { available: false },
    } as ReturnType<typeof useWorkspaceEnvironment>);
    renderDiff("conv_1", "a.ts", { requested: true });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([false, true])(
    "does not retry an early 404 when discovery resolves mid-request: %s",
    async (discoveryResolves) => {
      setHooks({ serveable: true });
      let resolveResponse!: (response: Response) => void;
      fetchMock.mockReturnValue(
        new Promise<Response>((resolve) => {
          resolveResponse = resolve;
        }),
      );
      const { result, rerender } = renderDiff("conv_1", "a.ts", { requested: true }, 3);
      if (discoveryResolves) {
        setHooks({ serveable: true, changedPaths: ["a.ts"] });
        rerender();
      }
      resolveResponse(mockResponse({}, { ok: false, status: 404 }));
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(result.current.failureCount).toBe(1);
      expect(fetchMock).toHaveBeenCalledTimes(1);
    },
  );

  it("does not bypass discovery after the changed-files query fails", () => {
    setHooks({ serveable: true });
    changedFilesMock.mockReturnValue({
      data: undefined,
      isError: true,
    } as ReturnType<typeof useWorkspaceChangedFiles>);
    renderDiff("conv_1", "a.ts", { requested: true });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not request a diff for a client-only temporary session", () => {
    setHooks({ serveable: true });
    renderDiff("temp:pending", "a.ts", { requested: true });
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("useFileDiff — request URL", () => {
  it("encodes each path segment individually, preserving structural slashes", async () => {
    // Per-segment encoding keeps "/" as the directory separator while
    // escaping spaces/specials; whole-string encoding would turn slashes
    // into %2F and break the FastAPI {path:path} route.
    setHooks({ serveable: true, changedPaths: ["src/a b.ts"] });
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        object: "session.environment.filesystem.file_diff",
        path: "src/a b.ts",
        before: null,
        after: null,
      }),
    );
    const { result } = renderDiff("conv with space", "src/a b.ts");
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv%20with%20space/resources/environments/default/diff/src/a%20b.ts",
    );
  });
});

describe("useFileDiff — error handling", () => {
  it("surfaces an error on non-2xx", async () => {
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));
    const { result } = renderDiff("conv_1", "a.ts");
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({ message: expect.stringContaining("500") });
  });

  it.each([
    [
      "runner error envelope",
      500,
      { error: { code: "git_status_failed", message: "git status timed out after 5.0s" } },
    ],
    ["server proxy detail", 502, { detail: "git status timed out after 5.0s" }],
  ])("surfaces the server's reason from a %s", async (_shape, status, body) => {
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    fetchMock.mockResolvedValueOnce(mockResponse(body, { ok: false, status }));
    const { result } = renderDiff("conv_1", "a.ts");
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({
      message: "git status timed out after 5.0s",
    });
  });

  it("surfaces a failed git read from its first response under the app's retry default", async () => {
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    fetchMock.mockResolvedValue(
      mockResponse({ detail: "git status timed out after 30.0s" }, { ok: false, status: 502 }),
    );
    // The app's QueryClient keeps TanStack's default of three retries.
    const { result } = renderDiff("conv_1", "a.ts", {}, 3);
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({ message: "git status timed out after 30.0s" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["a 503", mockResponse({}, { ok: false, status: 503 })],
    [
      "a gateway's 502 page",
      {
        ok: false,
        status: 502,
        statusText: "Bad Gateway",
        json: async () => JSON.parse("<html>"),
      } as unknown as Response,
    ],
    [
      "a 502 for a runner the server couldn't reach",
      mockResponse({ detail: "runner resource endpoint unavailable" }, { ok: false, status: 502 }),
    ],
    [
      "a 502 for a runner error without a reason",
      mockResponse({ detail: "runner resource endpoint failed" }, { ok: false, status: 502 }),
    ],
  ])("keeps the client's retries for %s", async (_failure, failedResponse) => {
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    fetchMock
      .mockResolvedValueOnce(failedResponse)
      .mockResolvedValueOnce(mockResponse({ path: "a.ts", before: "old", after: "new" }));
    const { result } = renderDiff("conv_1", "a.ts", {}, 3);
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("reloads a failed git read once the changed-files list next succeeds", async () => {
    setHooks({ serveable: true, changedPaths: ["a.ts"] });
    fetchMock.mockResolvedValueOnce(
      mockResponse({ detail: "git status timed out after 30.0s" }, { ok: false, status: 502 }),
    );
    const { result, rerender } = renderDiff("conv_1", "a.ts", {}, 3);
    await waitFor(() => expect(result.current.isError).toBe(true));

    fetchMock.mockResolvedValueOnce(mockResponse({ path: "a.ts", before: "old", after: "new" }));
    setHooks({ serveable: true, changedPaths: ["a.ts"], dataUpdatedAt: 2 });
    rerender();
    await waitFor(() => expect(result.current.data?.after).toBe("new"));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("fetchFileDiff", () => {
  it("reads one file's diff, and can be cancelled", async () => {
    fetchMock.mockResolvedValue(mockResponse({ path: "a.ts", before: "old", after: "new" }));
    const controller = new AbortController();

    expect(await fetchFileDiff("conv_1", "src/a.ts", controller.signal)).toMatchObject({
      after: "new",
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain(
      "/v1/sessions/conv_1/resources/environments/default/diff/src/a.ts",
    );
    expect((init as RequestInit | undefined)?.signal).toBe(controller.signal);
  });

  it("stamps a diff with when its request started, not when it arrived", async () => {
    let answer: (response: Response) => void = () => {};
    fetchMock.mockReturnValue(
      new Promise<Response>((resolve) => {
        answer = resolve;
      }),
    );
    const now = vi.spyOn(Date, "now").mockReturnValue(1_000);
    onTestFinished(() => now.mockRestore());
    const reading = fetchFileDiff("conv_1", "a.ts");
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled());
    now.mockReturnValue(5_000);
    answer(mockResponse({ path: "a.ts", before: "old", after: "new" }));

    expect((await reading).requestedAt).toBe(1_000);
  });

  it("keys every diff surface's cache the same way", () => {
    expect(fileDiffQueryKey("conv_1", "a.ts")).toEqual(["file-diff", "conv_1", "a.ts"]);
  });
});
