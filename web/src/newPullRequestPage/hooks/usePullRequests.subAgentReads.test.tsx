// A sub-agent's PR in a session's view reads through the sub-agent that links it, never through
// the viewed session, which doesn't; the session's own facts still come from its own read.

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
  PullRequestLinkingSessionsContext,
  usePullRequestReadSession,
} from "./pullRequestReadSession";
import {
  type PullRequestInfo,
  usePullRequestChangedFiles,
  usePullRequestDiff,
  usePullRequestInfo,
  withViewedSessionFacts,
} from "./usePullRequests";

const PARENT = "conv_parent";
const CHILD = "conv_child";
const PR = "https://github.com/acme/app/pull/7";
const fetchMock = vi.fn();

const OWN_PR = {
  url: "https://github.com/acme/app/pull/1",
  host: "github.com",
  repository: "acme/app",
  number: 1,
  relationship: "attached",
} as const;

/** What each session's host answers: the child links PR 7, the parent only PR 1. */
function info(sessionId: string, prUrl: string | null): PullRequestInfo {
  const child = sessionId === CHILD;
  return {
    object: "session.github.info",
    available: true,
    provider: "github",
    tracking_available: true,
    branch: child ? "fix-parser" : "main",
    prs: child ? [{ ...OWN_PR, url: PR, number: 7 }] : [OWN_PR],
    selected_pr_url: prUrl ?? undefined,
    pr:
      prUrl === PR && child
        ? { number: 7, title: "Fix the parser", state: "MERGED", url: PR, head_sha: "a".repeat(40) }
        : null,
  } as PullRequestInfo;
}

/** The PR a request names in its `pr_url` query or body field, if any. */
function pullRequestOf(input: RequestInfo | URL, init?: RequestInit): string | null {
  const query = new URL(String(input), "http://localhost").searchParams.get("pr_url");
  if (query !== null) return query;
  const body: unknown = typeof init?.body === "string" ? JSON.parse(init.body) : null;
  return body && typeof body === "object" && "pr_url" in body ? String(body.pr_url) : null;
}

/** Each request's session and whether it names PR 7. */
const requests = () =>
  fetchMock.mock.calls.map(([input, init]) => ({
    session: /\/v1\/sessions\/([^/]+)\//.exec(String(input))?.[1],
    namesPullRequest: pullRequestOf(input, init) === PR,
  }));

/** The parent's view, whose list reads `linkingSessionOf`'s PRs through their sub-agent. */
function linkingSessionsOf(linkingSessionOf?: (url: string) => string | undefined) {
  return linkingSessionOf ? { conversationId: PARENT, linkingSessionOf } : null;
}

function render<Result>(
  hook: () => Result,
  linkingSessionOf?: (url: string) => string | undefined,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const linking = linkingSessionsOf(linkingSessionOf);
  return renderHook(hook, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>
        <PullRequestLinkingSessionsContext.Provider value={linking}>
          {children}
        </PullRequestLinkingSessionsContext.Provider>
      </QueryClientProvider>
    ),
  });
}

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const session = /\/v1\/sessions\/([^/]+)\//.exec(url)?.[1] ?? "";
    const prUrl = pullRequestOf(input, init) === PR ? PR : null;
    if (url.includes("/diff")) {
      return new Response(JSON.stringify({ object: "session.github.pr_diff", patch: "" }));
    }
    if (url.includes("/changes")) {
      return new Response(JSON.stringify({ object: "list", data: [], has_more: false }));
    }
    return new Response(JSON.stringify(info(session, prUrl)), { status: 200 });
  });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("reads a sub-agent's PR through that sub-agent, and the session's own list through the session", async () => {
  const { result } = render(() => usePullRequestInfo(PARENT, { prUrl: PR, linkingSession: CHILD }));
  await waitFor(() => expect(result.current.data?.pr?.state).toBe("MERGED"));
  await waitFor(() => expect(result.current.data?.prs?.map((pr) => pr.number)).toEqual([1]));
  expect(result.current.data?.branch).toBe("main");
  // The PR's read goes only to the sub-agent; the session reads only its own facts.
  expect(requests().filter((request) => request.namesPullRequest)).toEqual([
    { session: CHILD, namesPullRequest: true },
  ]);
  expect(requests().filter((request) => request.session === PARENT)).toEqual([
    { session: PARENT, namesPullRequest: false },
  ]);
});

it("reads a session's own PR through the session alone, as before", async () => {
  const { result } = render(() => usePullRequestInfo(PARENT, { prUrl: PR }));
  await waitFor(() => expect(result.current.isFetched).toBe(true));
  expect(requests()).toEqual([{ session: PARENT, namesPullRequest: true }]);
});

it("reads a sub-agent's PR files and diff through that sub-agent in the session's view", async () => {
  const linkingSessionOf = (url: string) => (url === PR ? CHILD : undefined);
  const { result } = render(
    () => ({
      readSession: usePullRequestReadSession(PARENT, PR).readSession,
      otherReadSession: usePullRequestReadSession(PARENT, OWN_PR.url).readSession,
      files: usePullRequestChangedFiles(PARENT, true, PR),
      diff: usePullRequestDiff(PARENT, true, PR),
    }),
    linkingSessionOf,
  );
  await waitFor(() => expect(result.current.files.isSuccess).toBe(true));
  await waitFor(() => expect(result.current.diff.isSuccess).toBe(true));
  expect(result.current.readSession).toBe(CHILD);
  expect(result.current.otherReadSession).toBe(PARENT);
  expect(new Set(requests().map((request) => request.session))).toEqual(new Set([CHILD]));
});

it("keeps the viewed session's own facts over the sub-agent's, and none before its read answers", () => {
  const pullRequestRead = info(CHILD, PR);
  const composed = withViewedSessionFacts(pullRequestRead, info(PARENT, null));
  expect(composed.pr?.title).toBe("Fix the parser");
  expect(composed.prs?.map((pr) => pr.number)).toEqual([1]);
  expect(composed.branch).toBe("main");
  // Until the session's own read answers, the sub-agent's list never stands in for it.
  const early = withViewedSessionFacts(pullRequestRead, undefined);
  expect(early.pr?.title).toBe("Fix the parser");
  expect(early.prs).toBeUndefined();
  expect(early.branch).toBeUndefined();
});
