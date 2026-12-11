// Once a PR's page has shown it, a read that comes back without it (gh rate limited or timed out
// on the host, which reads the same as lost access) keeps the PR and fails instead of blanking it.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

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

import { resetHostTransportRecovery } from "@/lib/hostTransportRecovery";
import { PullRequestRefreshFailedError } from "@/lib/pullRequestRefreshFailure";
import { forgetRepositoryAccounts } from "@/pullRequestPage/pullRequestAccountScope";
import { type PullRequestInfo, usePullRequestInfo } from "./usePullRequests";

vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);

const PR = "https://github.com/acme/app/pull/7";
const ACCOUNT = { login: "octocat", host: "github.com", active: true, state: "success" };

function loaded(title: string): Record<string, unknown> {
  return {
    object: "session.github.info",
    available: true,
    provider: "github",
    gh_available: true,
    authenticated: true,
    accounts: [ACCOUNT],
    selected_account: "octocat",
    repo: { name_with_owner: "acme/app", host: "github.com" },
    selected_pr_url: PR,
    pr: {
      number: 7,
      title,
      state: "OPEN",
      url: PR,
      is_draft: false,
      author: "octocat",
      base_ref: "main",
      head_ref: "feature",
      checks: { passing: 0, failing: 0, pending: 0, cancelled: 0, skipped: 0, total: 0, runs: [] },
      comments: [],
      reviewers: [],
    },
  };
}

// What the host answers when `gh pr view` failed: signed in, but no PR and not authenticated.
const UNOPENED = {
  object: "session.github.info",
  available: true,
  provider: "github",
  gh_available: true,
  authenticated: false,
  accounts: [ACCOUNT],
  selected_account: "octocat",
  repo: { name_with_owner: "acme/app", host: "github.com" },
  selected_pr_url: PR,
  pr: null,
};

let answers: Record<string, unknown>[] = [];
let seen: { info?: PullRequestInfo; error?: unknown } = {};

let poll = false;
// The session's own read, whose PR is the session's default, rather than one PR's.
let sessionWide = false;

function Probe() {
  const info = usePullRequestInfo("conv_1", sessionWide ? { poll } : { prUrl: PR, poll });
  seen = { info: info.data, error: info.error };
  return null;
}

function renderProbe() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );
  return client;
}

beforeEach(() => {
  seen = {};
  poll = false;
  sessionWide = false;
  resetHostTransportRecovery();
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () => new Response(JSON.stringify(answers.length > 1 ? answers.shift() : answers[0])),
    ),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a PR's read after the page has shown it", () => {
  it.each([
    ["gh pr view failed", UNOPENED, /couldn’t open the repository/],
    [
      "the host's sign-in check gave no answer",
      { ...UNOPENED, accounts: [], accounts_check: "failed" },
      /sign-in/,
    ],
  ])("keeps the PR and fails when %s", async (_case, failed, reason) => {
    answers = [loaded("Add offline PRs"), failed];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    await act(() => client.refetchQueries());

    await waitFor(() => expect(seen.error).toBeInstanceOf(PullRequestRefreshFailedError));
    expect(seen.info?.pr?.title).toBe("Add offline PRs");
    expect((seen.error as Error).message).toMatch(reason);
  });

  it("shows the next good read once one comes back", async () => {
    answers = [loaded("Add offline PRs"), UNOPENED, loaded("Renamed")];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));
    await act(() => client.refetchQueries());
    await waitFor(() => expect(seen.error).toBeInstanceOf(PullRequestRefreshFailedError));

    await act(() => client.refetchQueries());

    await waitFor(() => expect(seen.info?.pr?.title).toBe("Renamed"));
    expect(seen.error).toBeNull();
  });

  it("shows a sign-in gh found failing, as a first read would", async () => {
    // gh checked the account and its token fails.
    const signedOut = { ...UNOPENED, accounts: [{ ...ACCOUNT, state: "error" }] };
    answers = [loaded("Add offline PRs"), signedOut];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    await act(() => client.refetchQueries());

    await waitFor(() => expect(seen.info?.pr).toBeNull());
    expect(seen.error).toBeNull();
  });

  it("shows the new account's answer after an account switch", async () => {
    answers = [loaded("Add offline PRs"), UNOPENED];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    // The switch saved another account for the repository; it can't open this PR.
    await act(async () => forgetRepositoryAccounts(client, { session: "conv_2", prUrl: PR }));

    await waitFor(() => expect(seen.info?.pr).toBeNull());
    expect(seen.error).toBeNull();
  });

  it("shows the host's answer on a first read that finds no PR", async () => {
    answers = [UNOPENED];
    renderProbe();

    await waitFor(() => expect(seen.info).toBeDefined());
    expect(seen.info?.pr).toBeNull();
    expect(seen.error).toBeNull();
  });
});

// The host's classified answer for a read that gave no PR.
function classified(pr_read: string, pr_read_reason: string): Record<string, unknown> {
  return { ...UNOPENED, pr_read, pr_read_reason };
}

describe("a PR read the host classified", () => {
  it("fails a first read GitHub gave no answer for, and retries it on the failure backoff", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      poll = true;
      answers = [classified("no_answer", "rate_limited")];
      renderProbe();
      await waitFor(() => expect(seen.error).toBeInstanceOf(PullRequestRefreshFailedError));
      expect((seen.error as Error).message).toBe(
        "GitHub is rate limiting the session’s host. Retrying.",
      );
      // With nothing loaded, the page shows what the failed read found.
      expect(seen.info?.pr_read_reason).toBe("rate_limited");
      const reads = () => vi.mocked(fetch).mock.calls.length;
      const first = reads();

      await act(async () => vi.advanceTimersByTimeAsync(59_000));
      expect(reads()).toBe(first);
      await act(async () => vi.advanceTimersByTimeAsync(1_500));
      await waitFor(() => expect(reads()).toBe(first + 1));
      await act(async () => vi.advanceTimersByTimeAsync(118_000));
      expect(reads()).toBe(first + 1);
      await act(async () => vi.advanceTimersByTimeAsync(3_000));
      await waitFor(() => expect(reads()).toBe(first + 2));
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps a shown PR through a refused read, with the host's reason", async () => {
    answers = [loaded("Add offline PRs"), classified("failed", "forbidden")];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    await act(() => client.refetchQueries());

    await waitFor(() => expect(seen.error).toBeInstanceOf(PullRequestRefreshFailedError));
    expect(seen.info?.pr?.title).toBe("Add offline PRs");
    expect((seen.error as Error).message).toBe(
      "GitHub refused this account access to this pull request.",
    );
  });

  it("replaces a shown PR when GitHub refused the host's sign-in", async () => {
    answers = [loaded("Add offline PRs"), classified("failed", "bad_credentials")];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    await act(() => client.refetchQueries());

    await waitFor(() => expect(seen.info?.pr).toBeNull());
    expect(seen.error).toBeNull();
    expect(seen.info?.pr_read_reason).toBe("bad_credentials");
  });

  it("shows the new account's no-answer read after an account switch, not the old PR", async () => {
    answers = [loaded("Add offline PRs"), classified("no_answer", "rate_limited")];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    await act(async () => forgetRepositoryAccounts(client, { session: "conv_2", prUrl: PR }));

    await waitFor(() => expect(seen.info?.pr).toBeNull());
    expect(seen.info?.pr_read).toBe("no_answer");
    expect(seen.error).toBeNull();
  });

  it("shows a later automatic read's rate limit after a refusal, still on the failure backoff", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      poll = true;
      answers = [classified("failed", "not_found"), classified("no_answer", "rate_limited")];
      const client = renderProbe();
      await waitFor(() => expect(seen.info?.pr_read_reason).toBe("not_found"));

      await act(() => client.refetchQueries());
      // The latest read's reason shows in place of the old refusal; the read still failed.
      await waitFor(() => expect(seen.info?.pr_read_reason).toBe("rate_limited"));
      expect(seen.error).toBeInstanceOf(PullRequestRefreshFailedError);
      const reads = () => vi.mocked(fetch).mock.calls.length;
      const first = reads();
      await act(async () => vi.advanceTimersByTimeAsync(59_000));
      expect(reads()).toBe(first);
      await act(async () => vi.advanceTimersByTimeAsync(1_500));
      await waitFor(() => expect(reads()).toBe(first + 1));
      await act(async () => vi.advanceTimersByTimeAsync(118_000));
      expect(reads()).toBe(first + 1);
      expect(seen.info?.pr_read_reason).toBe("rate_limited");
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows the new default PR's no-answer read, not the PR it replaced, still failing", async () => {
    sessionWide = true;
    // A was the session's default; once it's unlinked, B is, and GitHub rate limits B's read.
    const other = `${PR}0`;
    answers = [
      loaded("Add offline PRs"),
      { ...classified("no_answer", "rate_limited"), selected_pr_url: other },
    ];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    await act(() => client.refetchQueries());

    await waitFor(() => expect(seen.info?.selected_pr_url).toBe(other));
    expect(seen.info?.pr).toBeNull();
    expect(seen.info?.pr_read_reason).toBe("rate_limited");
    // Still a failed read, so the failure backoff paces the next.
    expect(seen.error).toBeInstanceOf(PullRequestRefreshFailedError);
  });

  it("shows a refused first read as the host's answer", async () => {
    answers = [classified("failed", "not_found")];
    renderProbe();

    await waitFor(() => expect(seen.info?.pr_read_reason).toBe("not_found"));
    expect(seen.error).toBeNull();
  });
});
