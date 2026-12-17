// `@` completions list the people the session's host search finds past the repository's
// listed candidates, as the reviewer picker does, and search nothing for a bare `@`.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

const host = vi.hoisted(() => ({ read: vi.fn() }));
vi.mock("@/pullRequestPage/pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  usePullRequestMethodServed: (_sessionId: string, method: string) => method === "searchReviewers",
}));
vi.mock("@/lib/pullRequestRpc", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  readPullRequestRpc: host.read,
}));
// The repository lists only its first candidate.
vi.mock("@/newPullRequestPage/hooks/usePullRequests", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  usePullRequestReviewCandidates: () => ({
    data: {
      object: "list",
      data: [{ login: "alice", kind: "user", name: null }],
      has_more: true,
    },
    isPending: false,
    isError: false,
  }),
}));

import { resetReviewerSearchCacheForTests } from "@/lib/reviewerSearchCache";

import { useCompletionPeople } from "./useCompletionPeople";

const SOURCE = {
  conversationId: "s1",
  prUrl: "https://github.com/acme/app/pull/1",
  participants: [],
  pullRequests: [],
};

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  host.read.mockReset();
  resetReviewerSearchCacheForTests();
  window.localStorage.clear();
});

it("offers someone past the listed candidates once the host search finds them", async () => {
  host.read.mockResolvedValue({
    object: "list",
    data: [{ login: "zed-dev", kind: "user", name: "Zed" }],
    has_more: false,
  });
  const { result } = renderHook(() => useCompletionPeople(SOURCE, "zed"), { wrapper });
  await waitFor(
    () => expect(result.current.people.map(({ login }) => login)).toEqual(["zed-dev"]),
    {
      timeout: 2000,
    },
  );
  expect(host.read).toHaveBeenCalledTimes(1);
});

it("searches nothing for a bare @", async () => {
  const { result } = renderHook(() => useCompletionPeople(SOURCE, ""), { wrapper });
  await new Promise((resolve) => {
    setTimeout(resolve, 300);
  });
  expect(host.read).not.toHaveBeenCalled();
  expect(result.current.people.map(({ login }) => login)).toEqual(["alice"]);
});
