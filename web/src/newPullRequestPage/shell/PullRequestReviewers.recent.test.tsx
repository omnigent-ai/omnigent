// The reviewer picker offers people before anything is typed, from what this app already
// knows: who this user asked before on this device, and who was asked on the same author's
// other PRs it has read. It reads the repository's candidates once for all its PRs.

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import type * as HostModule from "@/lib/host";
import type * as IdentityModule from "@/lib/identity";
import {
  recordRequestedReviewers,
  requestedReviewersOwner,
  resetRequestedReviewersForTests,
} from "@/lib/requestedReviewers";
import type {
  PullRequestInfo,
  PullRequestReviewCandidate,
  PullRequestReviewer,
} from "@/newPullRequestPage/hooks/usePullRequests";
import { PullRequestReviewers } from "./PullRequestReviewers";

vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);
// Requested reviewers are kept for a signed-in user on a known server.
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => "user-1",
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => "https://server-a.example.com",
}));

const PR_URL = "https://github.com/acme/app/pull/7";
const OTHER_PR = "https://github.com/acme/app/pull/8";
const REVIEWERS_PATH = "/v1/sessions/conv_1/resources/github/reviewers";
const alice: PullRequestReviewCandidate = { login: "alice", kind: "user", name: "Alice Liddell" };

/** Stub fetch: the candidate list answers `listed`, and reviewer requests succeed. */
function stubFetch(listed: () => Response | Promise<Response>) {
  const reads = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname !== REVIEWERS_PATH) {
        return Promise.resolve(new Response("{}", { status: 404 }));
      }
      if (init?.method === "POST") {
        const { add } = JSON.parse(String(init.body)) as { add: PullRequestReviewer[] };
        return Promise.resolve(
          json({ reviewers: add.map((reviewer) => ({ ...reviewer, state: "PENDING" })) }),
        );
      }
      reads();
      return Promise.resolve(listed());
    }),
  );
  return reads;
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

const never = () => new Promise<Response>(() => {});

/** An overview read of `prUrl`, as the panel caches it. */
function overview(
  prUrl: string,
  author: string,
  reviewers: PullRequestReviewer[],
): PullRequestInfo {
  return {
    object: "session.github.info",
    available: true,
    selected_pr_url: prUrl,
    pr: {
      number: Number(prUrl.split("/").at(-1)),
      title: "Change",
      state: "OPEN",
      url: prUrl,
      is_draft: false,
      author,
      base_ref: "main",
      head_ref: "change",
      checks: { passing: 0, failing: 0, pending: 0, total: 0, runs: [] },
      reviewers,
    },
  };
}

function renderReviewers(client: QueryClient, prUrl = PR_URL) {
  client.setQueryData(["pr-page-github-info", "conv_1", prUrl], overview(prUrl, "dev", []));
  return render(
    <QueryClientProvider client={client}>
      <PullRequestReviewers
        conversationId="conv_1"
        prUrl={prUrl}
        reviewers={[]}
        author="dev"
        editable
      />
    </QueryClientProvider>,
  );
}

const newClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });

function openPicker() {
  fireEvent.click(screen.getByRole("button", { name: "Request reviewers" }));
}

function closePicker() {
  fireEvent.keyDown(screen.getByRole("combobox", { name: "Filter reviewers" }), {
    key: "Escape",
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  resetRequestedReviewersForTests();
  window.localStorage.clear();
});

it("shows people asked before under Recent while the repository's candidates load", async () => {
  recordRequestedReviewers(PR_URL, [{ login: "kim", kind: "user" }], requestedReviewersOwner());
  stubFetch(never);
  renderReviewers(newClient());
  openPicker();

  const recent = await screen.findByRole("group", { name: "Recent" });
  expect(within(recent).getByRole("option", { name: /^kim/ })).toBeVisible();
  expect(screen.getByText("Loading the rest of the reviewers…")).toHaveAttribute("role", "status");
});

it("keeps Recent usable when the repository's candidates can't be read", async () => {
  recordRequestedReviewers(PR_URL, [{ login: "kim", kind: "user" }], requestedReviewersOwner());
  stubFetch(() => json({ detail: "GitHub is unavailable" }, 502));
  renderReviewers(newClient());
  openPicker();

  expect(await screen.findByText(/^Couldn't load who can review in acme\/app/)).toBeVisible();
  const recent = screen.getByRole("group", { name: "Recent" });
  fireEvent.click(within(recent).getByRole("option", { name: /^kim/ }));
  expect(within(recent).getByRole("option", { name: /^kim/ })).toHaveAttribute(
    "aria-checked",
    "true",
  );
});

it("offers a login typed and requested on one PR under Recent on the next", async () => {
  stubFetch(() => json({ object: "list", data: [alice], has_more: true }));
  const client = newClient();
  const first = renderReviewers(client);
  openPicker();
  fireEvent.change(screen.getByRole("combobox", { name: "Filter reviewers" }), {
    target: { value: "kim" },
  });
  fireEvent.click(await screen.findByRole("option", { name: /^kim\s*Not in list/ }));
  closePicker();
  await waitFor(() =>
    expect(screen.queryByRole("listitem", { name: "kim: Requesting…" })).toBeNull(),
  );
  first.unmount();

  renderReviewers(client, OTHER_PR);
  openPicker();
  const recent = await screen.findByRole("group", { name: "Recent" });
  expect(within(recent).getByRole("option", { name: /^kim/ })).toBeVisible();
});

it("offers who was asked on the author's other PRs here, however they were asked", async () => {
  stubFetch(never);
  const client = newClient();
  // Read already: the same author's PR with reviewers an agent asked, and another author's.
  client.setQueryData(
    ["pr-page-github-info", "conv_2", OTHER_PR],
    overview(OTHER_PR, "dev", [
      { login: "kim", kind: "user", state: "PENDING" },
      { login: "core", kind: "team", state: "PENDING" },
    ]),
  );
  const elsewhere = "https://github.com/acme/web/pull/2";
  client.setQueryData(
    ["pr-page-github-info", "conv_3", elsewhere],
    overview(elsewhere, "someone-else", [{ login: "lee", kind: "user", state: "PENDING" }]),
  );
  renderReviewers(client);
  openPicker();

  const recent = await screen.findByRole("group", { name: "Recent" });
  expect(
    within(recent)
      .getAllByRole("option")
      .map((option) => option.textContent),
  ).toEqual(["kim", "Team core"]);
});

it("reads the repository's candidates once for its PRs in a session", async () => {
  const reads = stubFetch(() => json({ object: "list", data: [alice], has_more: false }));
  const client = newClient();
  const first = renderReviewers(client);
  openPicker();
  expect(await screen.findByRole("option", { name: /^alice/ })).toBeVisible();
  closePicker();
  first.unmount();

  renderReviewers(client, OTHER_PR);
  openPicker();
  expect(await screen.findByRole("option", { name: /^alice/ })).toBeVisible();
  await act(async () => {});
  expect(reads).toHaveBeenCalledTimes(1);
});
