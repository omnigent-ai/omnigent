// The session branch's PR listed by the session's host (ListBranchPullRequests), in place
// of the one the session info inferred; without the host's method the info stands.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as CapabilitiesModule from "@/lib/capabilities";
import type * as PullRequestRpcModule from "@/lib/pullRequestRpc";

// The `github_read_budget` flag, off unless a test turns it on, as with an older server.
const budget = vi.hoisted(() => ({ on: false }));
vi.mock("@/lib/capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  githubReadBudgetEnabled: () => budget.on,
}));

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
const host = vi.hoisted(() => ({
  serves: true,
  listBranch: vi.fn<(branch: string) => Promise<unknown>>(),
}));
vi.mock("@/pullRequestPage/pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  usePullRequestMethodServed: (_sessionId: string, method: string) =>
    host.serves && method === "listBranchPullRequests",
}));
vi.mock("@/lib/pullRequestRpc", async (importOriginal) => {
  const actual = (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(
    await importOriginal<typeof PullRequestRpcModule>(),
  );
  return {
    ...actual,
    readPullRequestRpc: (async (conversationId, method, read, signal) => {
      if (method !== "listBranchPullRequests") {
        return actual.readPullRequestRpc(conversationId, method, read, signal);
      }
      let branch = "";
      await read({
        listBranchPullRequests: async (request: { branch: string }) => {
          branch = request.branch;
          return {};
        },
      } as never);
      return host.listBranch(branch);
    }) as typeof actual.readPullRequestRpc,
  };
});

import { refreshSessionPullRequests } from "@/hooks/refreshSessionPullRequests";
import { chooseBranchPullRequest, resetBranchChoicesForTests } from "@/lib/branchPullRequest";
import { resetHostTransportRecovery } from "@/lib/hostTransportRecovery";
import { type PullRequestInfo, usePullRequestInfo } from "./usePullRequests";

const FOUND = "https://github.com/acme/app/pull/7";
const HOST_INFERRED = "https://github.com/acme/app/pull/99";

const row = (url: string, number: number) => ({
  url,
  number,
  title: `PR ${number}`,
  state: "OPEN",
  is_draft: false,
  updated_at: "2026-01-01T00:00:00Z",
  head_ref: "feature",
});

/** The session's info: on `branch`, listing the PR it inferred from it. */
function stubSessionInfo(branch = "feature") {
  const info = {
    object: "session.github.info",
    available: true,
    provider: "github",
    tracking_available: true,
    branch,
    repo: { name_with_owner: "acme/app" },
    prs: [
      {
        url: HOST_INFERRED,
        host: "github.com",
        repository: "acme/app",
        number: 99,
        relationship: "inferred",
      },
    ],
    selected_pr_url: HOST_INFERRED,
    pr: null,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(info))),
  );
}

const seen: { info?: PullRequestInfo } = {};

function Probe({ findBranch = true, poll }: { findBranch?: boolean; poll?: boolean }) {
  seen.info = usePullRequestInfo("conv_1", { findBranch, poll }).data;
  return null;
}

function renderProbe(props: { findBranch?: boolean; poll?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <Probe {...props} />
    </QueryClientProvider>,
  );
  return client;
}

const urls = () => seen.info?.prs?.map((pr) => pr.url);

beforeEach(() => {
  seen.info = undefined;
  host.serves = true;
  host.listBranch.mockReset();
  host.listBranch.mockResolvedValue({
    object: "list",
    data: [row(FOUND, 7)],
    has_more: false,
  });
});

afterEach(() => {
  cleanup();
  budget.on = false;
  vi.useRealTimers();
  vi.unstubAllGlobals();
  resetBranchChoicesForTests();
  resetHostTransportRecovery();
});

describe("where the host lists a branch's pull requests", () => {
  it("asks for the session's branch, and its PR replaces the inferred one, selected", async () => {
    stubSessionInfo();
    renderProbe();
    await waitFor(() => expect(urls()).toEqual([FOUND]));
    expect(host.listBranch).toHaveBeenCalledWith("feature");
    expect(seen.info?.selected_pr_url).toBe(FOUND);
    expect(seen.info?.prs?.[0]).toMatchObject({
      relationship: "inferred",
      provider: "github",
      found_for_branch: true,
    });
    expect(seen.info?.branch_discovery).toBeUndefined();
  });

  it("asks which PR when it lists several, and applies the choice", async () => {
    host.listBranch.mockResolvedValue({
      data: [row(FOUND, 7), row(`${FOUND}0`, 70)],
      has_more: false,
    });
    stubSessionInfo();
    renderProbe();
    await waitFor(() => expect(seen.info?.branch_discovery?.status).toBe("ambiguous"));
    expect(urls()).toEqual([]);
    act(() => chooseBranchPullRequest({ sessionId: "conv_1", branch: "feature" }, { url: FOUND }));
    await waitFor(() => expect(urls()).toEqual([FOUND]));
    expect(seen.info?.branch_discovery).toBeUndefined();
  });

  it("shows a failed lookup's notice and keeps the session info", async () => {
    host.listBranch.mockRejectedValue(
      new Error("GitHub couldn't list this branch's pull requests."),
    );
    stubSessionInfo();
    renderProbe();
    await waitFor(() => expect(seen.info?.branch_discovery?.status).toBe("failed"));
    expect(urls()).toEqual([HOST_INFERRED]);
  });

  it("isn't asked on a detached HEAD", async () => {
    stubSessionInfo("HEAD");
    renderProbe();
    await waitFor(() => expect(urls()).toEqual([HOST_INFERRED]));
    expect(host.listBranch).not.toHaveBeenCalled();
  });

  it("isn't asked by callers that don't, such as sidebar rows", async () => {
    stubSessionInfo();
    renderProbe({ findBranch: false });
    await waitFor(() => expect(urls()).toEqual([HOST_INFERRED]));
    expect(host.listBranch).not.toHaveBeenCalled();
  });
});

describe("where the host doesn't list a branch's pull requests", () => {
  it("shows the session info as it is, with no notice", async () => {
    host.serves = false;
    stubSessionInfo();
    renderProbe();
    await waitFor(() => expect(urls()).toEqual([HOST_INFERRED]));
    expect(seen.info?.branch_discovery).toBeUndefined();
    expect(seen.info?.branch_looked_up).toBeUndefined();
    expect(host.listBranch).not.toHaveBeenCalled();
  });
});

describe("a polled branch lookup with the read budget", () => {
  it.each([
    [false, 7],
    [true, 1],
  ])("with the flag %s, asks %i times in a minute once it found the PR", async (on, asks) => {
    vi.useFakeTimers();
    budget.on = on;
    stubSessionInfo();
    renderProbe({ poll: true });
    await act(() => vi.advanceTimersByTimeAsync(0));
    await act(() => vi.advanceTimersByTimeAsync(60_000));

    expect(urls()).toEqual([FOUND]);
    // Off: every 10 s, as before. On: found once, it isn't asked again until a refresh.
    expect(host.listBranch).toHaveBeenCalledTimes(asks);
  });

  it("keeps asking while the branch has no PR, with the flag on", async () => {
    vi.useFakeTimers();
    budget.on = true;
    host.listBranch.mockResolvedValue({ object: "list", data: [], has_more: false });
    stubSessionInfo();
    renderProbe({ poll: true });
    await act(() => vi.advanceTimersByTimeAsync(0));
    await act(() => vi.advanceTimersByTimeAsync(60_000));

    expect(host.listBranch.mock.calls.length).toBeGreaterThan(1);
  });

  it("asks again on the panel's Refresh once it stopped, and shows the new answer", async () => {
    vi.useFakeTimers();
    budget.on = true;
    stubSessionInfo();
    const client = renderProbe({ poll: true });
    await act(() => vi.advanceTimersByTimeAsync(0));
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(urls()).toEqual([FOUND]);
    expect(host.listBranch).toHaveBeenCalledTimes(1);

    // The found PR merged, and the branch now has two open ones.
    host.listBranch.mockResolvedValue({
      data: [row(`${FOUND}0`, 70), row(`${FOUND}1`, 71)],
      has_more: false,
    });
    await act(async () => {
      await refreshSessionPullRequests(client, "conv_1");
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(host.listBranch).toHaveBeenCalledTimes(2);
    expect(seen.info?.branch_discovery?.status).toBe("ambiguous");
  });
});
