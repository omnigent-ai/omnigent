// Reviewer search through the session's host: offered only where the host serves
// SearchReviewers for a GitHub PR; what it finds is listed ahead of what past searches kept.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const host = vi.hoisted(() => ({ serves: true, read: vi.fn() }));
vi.mock("@/pullRequestPage/pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  usePullRequestMethodServed: (_sessionId: string, method: string) =>
    host.serves && method === "searchReviewers",
}));
vi.mock("@/lib/pullRequestRpc", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  readPullRequestRpc: host.read,
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getCurrentUserId: () => "user-1",
}));
vi.mock("@/lib/durableServerScope", () => ({ durableServerScope: () => "server-a" }));

import type { WorkspaceClient } from "@/lib/workspaceApi";
import {
  rememberReviewerSearch,
  resetReviewerSearchCacheForTests,
} from "@/lib/reviewerSearchCache";

import {
  parseReviewerSearch,
  useHostReviewerSearch,
  useHostReviewerSearchOffered,
} from "./useHostReviewerSearch";

const PR = "https://github.com/acme/app/pull/42";

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  host.serves = true;
  host.read.mockReset();
  resetReviewerSearchCacheForTests();
});
afterEach(() => resetReviewerSearchCacheForTests());

describe("useHostReviewerSearchOffered", () => {
  it("is offered on a GitHub PR the host searches", () => {
    const offered = () =>
      renderHook(() => useHostReviewerSearchOffered("s1", PR), { wrapper }).result.current;
    expect(offered()).toBe(true);
    host.serves = false;
    expect(offered()).toBe(false);
  });
});

describe("useHostReviewerSearch", () => {
  it("searches what's typed and lists its finds ahead of the kept ones, once each", async () => {
    rememberReviewerSearch("github.com", "acme/app", {
      people: [
        { login: "kept", name: null },
        { login: "Octo", name: null },
      ],
      teams: [],
    });
    // The host's SearchReviewers answer, as omnigent/runner/github_search.py shapes it.
    host.read.mockResolvedValue({
      object: "list",
      data: [
        { login: "octo", kind: "user", name: "Octo Cat" },
        { login: "core", kind: "team", name: "Core" },
      ],
      has_more: false,
    });
    const { result } = renderHook(() => useHostReviewerSearch("s1", PR, "oc", true), {
      wrapper,
    });
    // Kept ones show before the search answers.
    expect(result.current.candidates.map(({ login }) => login)).toEqual(["kept", "Octo"]);
    await waitFor(() => expect(result.current.searching).toBe(false), { timeout: 2000 });
    expect(result.current.candidates).toEqual([
      { kind: "user", login: "octo", name: "Octo Cat" },
      { kind: "team", login: "core", name: "Core" },
      { kind: "user", login: "kept", name: null },
    ]);
    const [[session, method, call]] = host.read.mock.calls;
    expect([session, method]).toEqual(["s1", "searchReviewers"]);
    const searchReviewers = vi.fn(async () => ({ payload: {} }));
    await call({ searchReviewers } as unknown as WorkspaceClient);
    expect(searchReviewers).toHaveBeenCalledWith({ prUrl: PR, text: "oc", pageSize: 20 });
  });

  it("searches nothing until something is typed", async () => {
    const { result } = renderHook(() => useHostReviewerSearch("s1", PR, "  ", true), {
      wrapper,
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 300);
    });
    expect(host.read).not.toHaveBeenCalled();
    expect(result.current.searching).toBe(false);
  });

  it("cancels a search once newer typing settles, and searches that once", async () => {
    const signals: AbortSignal[] = [];
    host.read.mockImplementation(
      (_session: string, _method: string, _call: unknown, signal: AbortSignal) => {
        signals.push(signal);
        return new Promise(() => {});
      },
    );
    const { rerender } = renderHook(({ query }) => useHostReviewerSearch("s1", PR, query, true), {
      wrapper,
      initialProps: { query: "oc" },
    });
    await waitFor(() => expect(host.read).toHaveBeenCalledTimes(1), { timeout: 2000 });
    rerender({ query: "oct" });
    rerender({ query: "octo" });
    await waitFor(() => expect(host.read).toHaveBeenCalledTimes(2), { timeout: 2000 });
    expect(host.read.mock.calls.map(([, , call]) => typeof call)).toEqual(["function", "function"]);
    expect(signals[0].aborted).toBe(true);
    expect(signals[1].aborted).toBe(false);
  });

  it("reads nothing while closed or where the host doesn't search", async () => {
    renderHook(() => useHostReviewerSearch("s1", PR, "oc", false), { wrapper });
    host.serves = false;
    const { result } = renderHook(() => useHostReviewerSearch("s1", PR, "oc", true), {
      wrapper,
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 300);
    });
    expect(host.read).not.toHaveBeenCalled();
    expect(result.current).toEqual({ candidates: [], searching: false });
  });
});

describe("parseReviewerSearch", () => {
  it("reads the host's people and teams and refuses an answer without a list", () => {
    expect(parseReviewerSearch({ object: "list", has_more: false })).toBeNull();
    expect(
      parseReviewerSearch({
        object: "list",
        data: [
          { login: "octo", kind: "user", name: "Octo Cat" },
          { login: "core", kind: "team", name: 1 },
          { login: 3, kind: "user" },
          { login: "ghost", kind: "bot" },
          null,
        ],
        has_more: true,
      }),
    ).toEqual({
      people: [{ login: "octo", name: "Octo Cat" }],
      teams: [{ slug: "core", name: null }],
    });
  });
});
