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

function Probe() {
  const info = usePullRequestInfo("conv_1", { prUrl: PR });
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
  resetHostTransportRecovery();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(answers.length > 1 ? answers.shift() : answers[0]))),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a PR's read after the page has shown it", () => {
  it("keeps the PR and fails when the read comes back without it", async () => {
    answers = [loaded("Add offline PRs"), UNOPENED];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    await act(() => client.refetchQueries());

    await waitFor(() => expect(seen.error).toBeInstanceOf(PullRequestRefreshFailedError));
    expect(seen.info?.pr?.title).toBe("Add offline PRs");
    expect((seen.error as Error).message).toMatch(/couldn’t open the repository/);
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

  it("shows a sign-out gh answered for, as a first read would", async () => {
    // gh's own check answered, and lists no account: the host is signed out.
    const signedOut = { ...UNOPENED, accounts: [], selected_account: null };
    answers = [loaded("Add offline PRs"), signedOut];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    await act(() => client.refetchQueries());

    await waitFor(() => expect(seen.info?.pr).toBeNull());
    expect(seen.error).toBeNull();
  });

  it("keeps the PR when the host's sign-in check itself gave no answer", async () => {
    answers = [loaded("Add offline PRs"), { ...UNOPENED, accounts: [], accounts_check: "failed" }];
    const client = renderProbe();
    await waitFor(() => expect(seen.info?.pr?.title).toBe("Add offline PRs"));

    await act(() => client.refetchQueries());

    await waitFor(() => expect(seen.error).toBeInstanceOf(PullRequestRefreshFailedError));
    expect(seen.info?.pr?.title).toBe("Add offline PRs");
  });

  it("shows the host's answer on a first read that finds no PR", async () => {
    answers = [UNOPENED];
    renderProbe();

    await waitFor(() => expect(seen.info).toBeDefined());
    expect(seen.info?.pr).toBeNull();
    expect(seen.error).toBeNull();
  });
});
