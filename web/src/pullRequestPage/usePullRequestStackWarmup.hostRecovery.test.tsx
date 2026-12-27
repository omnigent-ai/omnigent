// A read ahead of a stack member goes through the member's real details read, so a host that
// doesn't answer it must leave the member's own view its whole recovery episode.

import { hashKey, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(),
  useSessionHostOnline: vi.fn(),
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: vi.fn(),
}));
vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);

import { useSessionHostOnline, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { resetReadPrioritiesForTests } from "@/hooks/pullRequestReadPriority";
import { hostTransportFailures, resetHostTransportRecovery } from "@/lib/hostTransportRecovery";
import {
  type PullRequestInfo,
  pullRequestInfoQueryOptions,
  usePullRequestInfo,
} from "@/newPullRequestPage/hooks/usePullRequests";
import { useChatStore } from "@/store/chatStore";

import { resetStackWarmupQueues, stackWarmupReads } from "./usePullRequestStackWarmup";

const SESSION = "conv_stack";
const PR_URL = "https://github.com/acme/app/pull/7";
const CONTEXT = {
  conversationId: SESSION,
  hostServeable: true,
  sessionFree: null,
  retry: () => false,
};
const fetchMock = vi.fn();

const READY: PullRequestInfo = {
  object: "session.github.info",
  available: true,
  provider: "github",
  branch: "feat/x",
  repo: { name_with_owner: "acme/app" },
  authenticated: true,
  gh_available: true,
  pr: null,
  selected_pr_url: PR_URL,
};

function gateway(status = 502): Response {
  return {
    ok: false,
    status,
    statusText: "Bad Gateway",
    json: async () => {
      throw new SyntaxError("not JSON");
    },
  } as unknown as Response;
}

function answer(info: PullRequestInfo): Response {
  return { ok: true, status: 200, json: async () => info } as unknown as Response;
}

/** Calls that reached the session's host. */
const hostCalls = () =>
  fetchMock.mock.calls.filter(([input]) => String(input).includes("/resources/github")).length;

let client: QueryClient;
const withClient = (ui: ReactNode) => (
  <QueryClientProvider client={client}>{ui}</QueryClientProvider>
);

function MemberView() {
  usePullRequestInfo(SESSION, { prUrl: PR_URL });
  return null;
}

beforeEach(() => {
  vi.useFakeTimers();
  client = new QueryClient();
  fetchMock.mockReset();
  fetchMock.mockResolvedValue(gateway());
  vi.stubGlobal("fetch", fetchMock);
  vi.mocked(useSessionRunnerOnline).mockReturnValue(true);
  vi.mocked(useSessionHostOnline).mockReturnValue(true);
  vi.mocked(useChatStore).mockImplementation((selector: unknown) =>
    typeof selector === "function"
      ? (selector as (s: { conversationId: null; sessionStatus: "idle" }) => unknown)({
          conversationId: null,
          sessionStatus: "idle",
        })
      : undefined,
  );
  resetStackWarmupQueues();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
  resetHostTransportRecovery();
  resetReadPrioritiesForTests();
  client.clear();
});

describe("reading a stack member ahead through a host that doesn't answer", () => {
  it("asks once and leaves the member's own view a fresh recovery episode", async () => {
    const [details] = stackWarmupReads([PR_URL], { queryClient: client, context: CONTEXT });
    const reading = details!.run().catch((error: unknown) => error);
    // Long enough for every retry a foreground read's episode allows.
    await vi.advanceTimersByTimeAsync(60_000);
    await reading;
    expect(hostCalls()).toBe(1);
    const { queryKey } = pullRequestInfoQueryOptions(CONTEXT, { prUrl: PR_URL });
    expect(hostTransportFailures(hashKey(queryKey))).toBe(0);

    // The host answers again, and moving to the member reads it.
    fetchMock.mockResolvedValue(answer(READY));
    render(withClient(<MemberView />));
    await vi.advanceTimersByTimeAsync(0);
    expect(hostCalls()).toBe(2);
    expect(client.getQueryState<PullRequestInfo>(queryKey)?.data?.selected_pr_url).toBe(PR_URL);
  });

  it("leaves a member whose own view is recovering to that view", async () => {
    const view = render(withClient(<MemberView />));
    await vi.advanceTimersByTimeAsync(0);
    expect(hostCalls()).toBe(1);
    view.unmount();
    const [details] = stackWarmupReads([PR_URL], { queryClient: client, context: CONTEXT });
    expect(details!.settled()).toBe(true);
    await details!.run();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(hostCalls()).toBe(1);
  });
});
