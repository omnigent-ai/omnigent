import { createElement, type ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useSessionWorktrees } from "./useSessionWorktrees";
import * as workspace from "./useWorkspaceChangedFiles";

const authenticatedFetchMock = vi.fn();
vi.mock("@/lib/identity", () => ({
  authenticatedFetch: (url: string) => authenticatedFetchMock(url),
}));

function res(status: number, body: unknown) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    text: async () => (typeof body === "string" ? body : JSON.stringify(body)),
  };
}

function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client }, children);
}

afterEach(() => {
  authenticatedFetchMock.mockReset();
  vi.restoreAllMocks();
});

describe("useSessionWorktrees", () => {
  it("returns the parsed worktrees on 200", async () => {
    authenticatedFetchMock.mockResolvedValue(
      res(200, {
        object: "list",
        data: [{ path: "/w", branch: "main", is_main: true, detached: false }],
      }),
    );
    const { result } = renderHook(() => useSessionWorktrees("c", "h", "/w"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data).toEqual({
      status: "ok",
      worktrees: [{ path: "/w", branch: "main", is_main: true, detached: false }],
    });
  });

  it("shares the turn-end refresh across readers without joining a pre-turn refetch", async () => {
    // The composer and both Diffs readers observe the same turn ending.
    const active = vi.spyOn(workspace, "useSessionActive").mockReturnValue(true);
    const listing = (branch: string) =>
      res(200, {
        object: "list",
        data: [{ path: "/w", branch, is_main: true, detached: false }],
      });
    authenticatedFetchMock.mockResolvedValueOnce(listing("main"));
    const { result, rerender } = renderHook(
      () => [
        useSessionWorktrees("c", "h", "/w"),
        useSessionWorktrees("c", "h", "/w"),
        useSessionWorktrees("c", "h", "/w"),
      ],
      { wrapper: wrapper() },
    );
    const setActive = (value: boolean) => {
      active.mockReturnValue(value);
      rerender();
    };
    const expectBranch = (branch: string) => {
      for (const reader of result.current) {
        expect(reader.data).toMatchObject({ worktrees: [{ branch }] });
      }
    };

    // With no cached data, TanStack keeps the initial request.
    setActive(false);
    await waitFor(() => expectBranch("main"));
    expect(authenticatedFetchMock).toHaveBeenCalledOnce();

    let finishOld!: () => void;
    const old = new Promise((resolve) => {
      finishOld = () => resolve(listing("old"));
    });
    authenticatedFetchMock.mockReturnValueOnce(old).mockResolvedValue(listing("new"));
    setActive(true);
    setActive(false);
    expect(authenticatedFetchMock).toHaveBeenCalledTimes(2);
    // A distinct turn can finish in the same tick, before the previous read settles.
    setActive(true);
    setActive(false);
    expect(authenticatedFetchMock).toHaveBeenCalledTimes(3);
    await waitFor(() => expectBranch("new"));
    await act(async () => {
      finishOld();
      await old;
    });
    expectBranch("new");
  });

  it("classifies a not-a-git-repo 400 as not_git", async () => {
    authenticatedFetchMock.mockResolvedValue(res(400, { detail: "fatal: not a git repository" }));
    const { result } = renderHook(() => useSessionWorktrees("c", "h", "/w"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data).toEqual({ status: "not_git" });
  });

  it("classifies any other 400 git failure as unknown", async () => {
    authenticatedFetchMock.mockResolvedValue(res(400, { detail: "git failed: index locked" }));
    const { result } = renderHook(() => useSessionWorktrees("c", "h", "/w"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data).toEqual({ status: "unknown" });
  });

  it("treats an offline host (409) as unknown, not not_git", async () => {
    authenticatedFetchMock.mockResolvedValue(res(409, { detail: "host offline" }));
    const { result } = renderHook(() => useSessionWorktrees("c", "h", "/w"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data).toEqual({ status: "unknown" });
  });

  it("marks a refusal (403) as unknown and denied, which asking again won't change", async () => {
    authenticatedFetchMock.mockResolvedValue(res(403, { detail: "not your host" }));
    const { result } = renderHook(() => useSessionWorktrees("c", "h", "/w"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data).toEqual({ status: "unknown", denied: true });
  });

  it("does not carry a prior workspace's result across a host switch", async () => {
    // hostA on /w → branchA; hostB on the SAME path → branchB. Without
    // placeholderData, the switch must go through an undefined (loading) state
    // rather than surfacing hostA's worktrees under hostB.
    authenticatedFetchMock.mockImplementation((url: string) =>
      Promise.resolve(
        res(200, {
          object: "list",
          data: [
            {
              path: "/w",
              branch: url.includes("hostA") ? "branchA" : "branchB",
              is_main: true,
              detached: false,
            },
          ],
        }),
      ),
    );
    const { result, rerender } = renderHook(
      ({ hostId }: { hostId: string }) => useSessionWorktrees("c", hostId, "/w"),
      { wrapper: wrapper(), initialProps: { hostId: "hostA" } },
    );
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data).toMatchObject({ worktrees: [{ branch: "branchA" }] });

    rerender({ hostId: "hostB" });
    // Immediately after the switch: no stale hostA data advertised as hostB's.
    expect(result.current.data).toBeUndefined();
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data).toMatchObject({ worktrees: [{ branch: "branchB" }] });
  });

  it("is disabled without a host or workspace", () => {
    const { result } = renderHook(() => useSessionWorktrees("c", null, "/w"), {
      wrapper: wrapper(),
    });
    expect(result.current.data).toBeUndefined();
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
  });
});
