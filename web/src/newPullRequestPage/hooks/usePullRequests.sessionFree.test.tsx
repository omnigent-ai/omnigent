// A session-free pull request view reads a PR, its files and its diff only through the session
// that links it, and with none known asks nothing at all, so the view can say so plainly.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: () => true,
  useSessionHostOnline: () => true,
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: (selector: unknown) =>
    typeof selector === "function"
      ? (selector as (state: { conversationId: null; sessionStatus: "idle" }) => unknown)({
          conversationId: null,
          sessionStatus: "idle",
        })
      : undefined,
}));
vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);

import {
  type SessionFreePullRequestScope,
  SessionFreePullRequestScopeContext,
} from "@/hooks/sessionFreePullRequestScope";

import { pullRequestReadSessionOf, usePullRequestReadSession } from "./pullRequestReadSession";
import {
  fetchPullRequestFileContents,
  usePullRequestChangedFiles,
  usePullRequestDiff,
  usePullRequestInfo,
} from "./usePullRequests";

const SCOPE = "pull-requests-page";
const PR = "https://github.com/acme/app/pull/7";
const fetchMock = vi.fn();

const INFO = {
  object: "session.github.info",
  available: true,
  provider: "github",
  selected_pr_url: PR,
  auth: { authenticated: true, hint: null, cli: null, accounts: [], selected_account: null },
  pr: { number: 7, title: "Linked elsewhere", state: "OPEN", url: PR, head_sha: "a".repeat(40) },
};

function read(scope: SessionFreePullRequestScope) {
  return readWith(scope, () => usePullRequestInfo(SCOPE, { prUrl: PR }));
}

function readWith<Result>(scope: SessionFreePullRequestScope, hook: () => Result) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return renderHook(hook, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>
        <SessionFreePullRequestScopeContext.Provider value={scope}>
          {children}
        </SessionFreePullRequestScopeContext.Provider>
      </QueryClientProvider>
    ),
  });
}

const requestedSessions = () =>
  fetchMock.mock.calls.map(([input]) => /\/v1\/sessions\/([^/]+)\//.exec(String(input))?.[1]);

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockResolvedValue(new Response(JSON.stringify(INFO), { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("asks nothing, and fails nothing, for a PR no known session links", async () => {
  const { result } = read({ id: SCOPE });
  await new Promise((resolve) => {
    setTimeout(resolve, 20);
  });
  expect(fetchMock).not.toHaveBeenCalled();
  expect(result.current.fetchStatus).toBe("idle");
  expect(result.current.error).toBeNull();
  expect(result.current.data).toBeUndefined();
});

it("reads a PR through the host of the session that links it", async () => {
  const { result } = read({
    id: SCOPE,
    linkingSessionOf: (url) => (url === PR ? { id: "conv_auth", name: "auth-fix" } : undefined),
  });
  await waitFor(() => expect(result.current.data?.pr?.title).toBe("Linked elsewhere"));
  expect(requestedSessions()).toEqual(["conv_auth"]);
});

it("reads a PR's files and diff through the session that links it", async () => {
  fetchMock.mockImplementation(async (input: RequestInfo | URL) =>
    String(input).includes("/diff")
      ? new Response(JSON.stringify({ object: "session.github.pr_diff", patch: "" }))
      : new Response(JSON.stringify({ object: "list", data: [], has_more: false })),
  );
  const { result } = readWith(
    {
      id: SCOPE,
      linkingSessionOf: (url) => (url === PR ? { id: "conv_auth", name: "auth" } : undefined),
    },
    () => ({
      files: usePullRequestChangedFiles(SCOPE, true, PR),
      diff: usePullRequestDiff(SCOPE, true, PR),
    }),
  );
  await waitFor(() => expect(result.current.files.isSuccess).toBe(true));
  await waitFor(() => expect(result.current.diff.isSuccess).toBe(true));
  expect(new Set(requestedSessions())).toEqual(new Set(["conv_auth"]));
});

it("asks nothing for a PR's files or diff when no known session links it", async () => {
  const { result } = readWith({ id: SCOPE }, () => ({
    files: usePullRequestChangedFiles(SCOPE, true, PR),
    diff: usePullRequestDiff(SCOPE, true, PR),
  }));
  await new Promise((resolve) => {
    setTimeout(resolve, 20);
  });
  expect(fetchMock).not.toHaveBeenCalled();
  expect(result.current.files.fetchStatus).toBe("idle");
  expect(result.current.diff.fetchStatus).toBe("idle");
});

/** Expand a file's unchanged lines as the panel does: through the PR's read session. */
async function expandLines(scope: SessionFreePullRequestScope) {
  const { result } = readWith(scope, () => usePullRequestReadSession(SCOPE, PR).readSession);
  return fetchPullRequestFileContents(result.current, "src/app.ts", "main", { pr_url: PR });
}

it("expands a file's unchanged lines through the session that links the PR", async () => {
  fetchMock.mockResolvedValue(
    new Response(
      JSON.stringify({
        object: "session.github.file_diff",
        path: "src/app.ts",
        before: "a",
        after: "b",
      }),
    ),
  );
  const contents = await expandLines({
    id: SCOPE,
    linkingSessionOf: (url) => (url === PR ? { id: "conv_auth", name: "auth" } : undefined),
  });
  expect(contents).toMatchObject({ before: "a", after: "b" });
  expect(requestedSessions()).toEqual(["conv_auth"]);
});

it("expands nothing, and asks nothing, when no known session links the PR", async () => {
  const contents = await expandLines({ id: SCOPE });
  expect(contents).toMatchObject({ before: null, after: null });
  expect(fetchMock).not.toHaveBeenCalled();
});

it.each([
  ["the view's own session", { sessionFree: null }, "conv_view"],
  [
    "a linking session the caller names",
    { sessionFree: null, linkingSession: "conv_sub" },
    "conv_sub",
  ],
  [
    "the session a session-free view knows links it",
    { sessionFree: { id: SCOPE, linkingSessionOf: () => ({ id: "conv_auth", name: "auth" }) } },
    "conv_auth",
  ],
  ["no session, in a session-free view that knows none", { sessionFree: { id: SCOPE } }, undefined],
])("reads every part of a PR through %s", (_case, input, expected) => {
  expect(pullRequestReadSessionOf({ conversationId: "conv_view", prUrl: PR, ...input })).toBe(
    expected,
  );
});
