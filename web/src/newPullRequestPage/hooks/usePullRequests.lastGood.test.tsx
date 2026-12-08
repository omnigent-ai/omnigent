// A poll whose host couldn't check gh's sign-in keeps the PR's last good answer, marked kept,
// instead of blanking the row or showing a sign-in error.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(),
  useSessionHostOnline: vi.fn(),
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: vi.fn(),
}));

import { useSessionHostOnline, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useChatStore } from "@/store/chatStore";
import { usePullRequestInfos, type PullRequestInfoRead } from "./usePullRequests";

vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);

const URL = "https://github.example.com/example/repo/pull/7";
const fetchMock = vi.fn();

function json(body: unknown): Response {
  return { ok: true, status: 200, statusText: "OK", json: async () => body } as Response;
}

const goodAnswer = {
  object: "session.github.info",
  available: true,
  provider: "github",
  selected_pr_url: URL,
  pr: { url: URL, number: 7, title: "Example change", state: "OPEN" },
  auth: {
    authenticated: true,
    hint: null,
    cli: { name: "gh", available: true },
    accounts: [{ login: "octo", active: true, state: "success", host: "github.example.com" }],
    selected_account: "octo",
  },
};
// The host's answer when gh's sign-in check gave no answer: no PR, no accounts, and its word
// that the check failed.
const uncheckedSignIn = {
  ...goodAnswer,
  pr: null,
  accounts_check: "failed",
  auth: { ...goodAnswer.auth, authenticated: false, accounts: [], selected_account: null },
};
// A real sign-out: the same, without a failed check.
const { accounts_check: _check, ...signedOut } = uncheckedSignIn;

let reads: PullRequestInfoRead[] = [];
function Probe() {
  reads = usePullRequestInfos("conv_1", [URL], { poll: false });
  return null;
}

beforeEach(() => {
  fetchMock.mockReset();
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
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

describe("usePullRequestInfos through a poll that couldn't check gh's sign-in", () => {
  it("keeps showing the PR's last good answer, marked kept", async () => {
    fetchMock.mockResolvedValueOnce(json(goodAnswer));
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>,
    );
    await vi.waitFor(() => expect(reads[0]?.data?.pr?.title).toBe("Example change"));

    fetchMock.mockResolvedValueOnce(json(uncheckedSignIn));
    await act(() => client.refetchQueries());

    expect(fetchMock).toHaveBeenCalledTimes(2);
    await vi.waitFor(() => expect(reads[0]?.data?.kept_after_failed_check).toBe(true));
    expect(reads[0]?.data?.pr?.title).toBe("Example change");
    expect(reads[0]?.data?.auth?.selected_account).toBe("octo");
    expect(reads[0]?.data?.kept_after_failed_check).toBe(true);
  });

  it("shows a sign-out on the next poll", async () => {
    fetchMock.mockResolvedValueOnce(json(goodAnswer));
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>,
    );
    await vi.waitFor(() => expect(reads[0]?.data?.pr?.title).toBe("Example change"));

    fetchMock.mockResolvedValueOnce(json(signedOut));
    await act(() => client.refetchQueries());

    await vi.waitFor(() => expect(reads[0]?.data?.pr).toBeNull());
    expect(reads[0]?.data?.auth?.authenticated).toBe(false);
    expect(reads[0]?.data?.kept_after_failed_check).toBeUndefined();
  });
});
