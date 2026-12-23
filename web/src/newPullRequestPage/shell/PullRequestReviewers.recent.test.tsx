// The reviewer picker offers people before anything is typed, from what this app already
// knows: who this user asked before on this device, and who was asked on the same author's
// other PRs it has read. It reads the repository's candidates once for all its PRs.

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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
// Any session's reviewers resource: the candidate list on GET, a request on POST.
const REVIEWERS_PATH = /^\/v1\/sessions\/[^/]+\/resources\/github\/reviewers$/;
const alice: PullRequestReviewCandidate = { login: "alice", kind: "user", name: "Alice Liddell" };

/** Stub fetch: the candidate list answers `listed`, and reviewer requests succeed. */
function stubFetch(listed: () => Response | Promise<Response>) {
  const reads = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (!REVIEWERS_PATH.test(url.pathname)) {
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

function renderReviewers(client: QueryClient, prUrl = PR_URL, conversationId = "conv_1") {
  client.setQueryData(["pr-page-github-info", conversationId, prUrl], overview(prUrl, "dev", []));
  return render(
    <QueryClientProvider client={client}>
      <PullRequestReviewers
        conversationId={conversationId}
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
  // Taken from what was read already: the only call is the candidates read the picker makes.
  expect(vi.mocked(fetch).mock.calls.map(([input]) => String(input))).toEqual([
    expect.stringMatching(/\/v1\/sessions\/conv_1\/resources\/github\/reviewers\?/),
  ]);
});

it("ranks typed matches as the repository lists them, whoever was asked on other PRs", async () => {
  const kia: PullRequestReviewCandidate = { login: "kia", kind: "user", name: null };
  const kiz: PullRequestReviewCandidate = { login: "kiz", kind: "user", name: null };
  const skimmer: PullRequestReviewCandidate = { login: "skimmer", kind: "user", name: null };
  stubFetch(() => json({ object: "list", data: [kia, kiz, skimmer], has_more: false }));
  const client = newClient();
  // Asked on the author's other PR: kiz, whom the repository lists too, and kimber, whom it doesn't.
  client.setQueryData(
    ["pr-page-github-info", "conv_2", OTHER_PR],
    overview(OTHER_PR, "dev", [
      { login: "kiz", kind: "user", state: "PENDING" },
      { login: "kimber", kind: "user", state: "PENDING" },
    ]),
  );
  renderReviewers(client);
  openPicker();
  const recent = await screen.findByRole("group", { name: "Recent" });
  expect(within(recent).getByRole("option", { name: /^kimber/ })).toBeVisible();
  await screen.findByRole("option", { name: /^kia/ });
  const filter = screen.getByRole("combobox", { name: "Filter reviewers" });
  const listed = () =>
    within(screen.getByRole("group", { name: "People" }))
      .getAllByRole("option")
      .map((option) => option.textContent ?? "")
      .filter((text) => !text.includes("Not in list"));

  // Seen on another PR isn't asked by this user: once something is typed, only the
  // repository's own list ranks, so kiz gets no lead and kimber isn't offered at all.
  fireEvent.change(filter, { target: { value: "ki" } });
  expect(listed().slice(0, 2)).toEqual(["kia", "kiz"]);
  expect(listed()).not.toContain("kimber");
  fireEvent.change(filter, { target: { value: "kim" } });
  expect(listed()).toEqual(["skimmer"]);
  // Typed in full, kimber is asked as any login the list doesn't name.
  fireEvent.change(filter, { target: { value: "kimber" } });
  expect(screen.getByRole("option", { name: /^kimber\s*Not in list/ })).toBeVisible();
});

it("lists someone under Recent once, not again under People", async () => {
  recordRequestedReviewers(PR_URL, [{ login: "alice", kind: "user" }], requestedReviewersOwner());
  stubFetch(() => json({ object: "list", data: [alice], has_more: false }));
  renderReviewers(newClient());
  openPicker();

  const recent = await screen.findByRole("group", { name: "Recent" });
  expect(within(recent).getByRole("option", { name: /^alice/ })).toBeVisible();
  await waitFor(() => expect(screen.queryByText("Loading the rest of the reviewers…")).toBeNull());
  expect(screen.getAllByRole("option", { name: /^alice/ })).toHaveLength(1);
  expect(screen.queryByRole("group", { name: "People" })).toBeNull();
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

it.each([
  ["another repository", "https://github.com/acme/web/pull/3", "conv_1"],
  ["another session", OTHER_PR, "conv_2"],
])("reads the candidates again for %s", async (_case, nextPr, nextSession) => {
  const reads = stubFetch(() => json({ object: "list", data: [alice], has_more: false }));
  const client = newClient();
  const first = renderReviewers(client);
  openPicker();
  expect(await screen.findByRole("option", { name: /^alice/ })).toBeVisible();
  closePicker();
  first.unmount();

  renderReviewers(client, nextPr, nextSession);
  openPicker();
  expect(await screen.findByRole("option", { name: /^alice/ })).toBeVisible();
  expect(reads).toHaveBeenCalledTimes(2);
});

it("removes someone from Recent with its X, for good, without requesting or withdrawing", async () => {
  const user = userEvent.setup();
  recordRequestedReviewers(PR_URL, [{ login: "kim", kind: "user" }], requestedReviewersOwner());
  stubFetch(() => json({ object: "list", data: [alice], has_more: false }));
  const client = newClient();
  // Asked on the author's other PR, as a bot or an agent might.
  client.setQueryData(
    ["pr-page-github-info", "conv_2", OTHER_PR],
    overview(OTHER_PR, "dev", [{ login: "review-bot", kind: "user", state: "PENDING" }]),
  );
  const first = renderReviewers(client);
  openPicker();
  const recent = await screen.findByRole("group", { name: "Recent" });
  expect(
    within(recent)
      .getAllByRole("option")
      .map((option) => option.textContent),
  ).toEqual(["kim", "review-bot"]);
  // Only Recent rows offer the X.
  const people = await screen.findByRole("group", { name: "People" });
  expect(within(people).getByRole("option", { name: /^alice/ })).toBeVisible();
  expect(within(people).queryByRole("button", { name: /from recent$/ })).toBeNull();

  // From the filter, Tab reaches each X; Space presses one and Enter the other, not the row.
  const filter = screen.getByRole("combobox", { name: "Filter reviewers" });
  filter.focus();
  await user.tab();
  expect(within(recent).getByRole("button", { name: "Remove kim from recent" })).toHaveFocus();
  await user.keyboard(" ");
  expect(
    within(recent)
      .getAllByRole("option")
      .map((option) => option.textContent),
  ).toEqual(["review-bot"]);
  expect(filter).toHaveFocus();
  await user.tab();
  expect(
    within(recent).getByRole("button", { name: "Remove review-bot from recent" }),
  ).toHaveFocus();
  await user.keyboard("{Enter}");
  expect(screen.queryByRole("group", { name: "Recent" })).toBeNull();
  expect(filter).toHaveFocus();
  // Nothing was checked, so closing sends nothing.
  expect(screen.queryByText(/to request/)).toBeNull();
  closePicker();
  await act(async () => {});
  expect(
    vi.mocked(fetch).mock.calls.filter(([, init]) => (init as RequestInit)?.method === "POST"),
  ).toEqual([]);
  first.unmount();

  // Still gone on the organization's next PR.
  renderReviewers(client, "https://github.com/acme/web/pull/3", "conv_4");
  openPicker();
  expect(await screen.findByRole("option", { name: /^alice/ })).toBeVisible();
  expect(screen.queryByRole("group", { name: "Recent" })).toBeNull();
});

it("removes the highlighted Recent row with Delete, and only a Recent row", async () => {
  const owner = requestedReviewersOwner();
  recordRequestedReviewers(PR_URL, [{ login: "kim", kind: "user" }], owner);
  recordRequestedReviewers(PR_URL, [{ login: "lee", kind: "user" }], owner);
  stubFetch(() => json({ object: "list", data: [alice], has_more: false }));
  renderReviewers(newClient());
  openPicker();
  const recent = await screen.findByRole("group", { name: "Recent" });
  const lee = within(recent).getByRole("option", { name: /^lee/ });
  expect(lee).toHaveAttribute("aria-keyshortcuts", "Delete");
  const people = await screen.findByRole("group", { name: "People" });
  const aliceRow = within(people).getByRole("option", { name: /^alice/ });
  expect(aliceRow).not.toHaveAttribute("aria-keyshortcuts");
  const filter = screen.getByRole("combobox", { name: "Filter reviewers" });

  // The list opens with its first row, lee, highlighted.
  await waitFor(() => expect(lee).toHaveAttribute("data-selected", "true"));
  // With kim's X focused, Delete takes kim, not the highlighted row, and refocuses the filter.
  const removeKim = within(recent).getByRole("button", { name: "Remove kim from recent" });
  removeKim.focus();
  fireEvent.keyDown(removeKim, { key: "Delete" });
  expect(
    within(recent)
      .getAllByRole("option")
      .map((option) => option.textContent),
  ).toEqual(["lee"]);
  expect(filter).toHaveFocus();

  // From the filter, Delete takes the highlighted row, and only a Recent one.
  fireEvent.keyDown(filter, { key: "ArrowDown" });
  expect(aliceRow).toHaveAttribute("data-selected", "true");
  fireEvent.keyDown(filter, { key: "Delete" });
  expect(within(recent).getByRole("option", { name: /^lee/ })).toBeVisible();
  fireEvent.keyDown(filter, { key: "ArrowUp" });
  fireEvent.keyDown(filter, { key: "Delete" });
  expect(screen.queryByRole("group", { name: "Recent" })).toBeNull();
  expect(filter).toHaveFocus();
  // Nothing was checked, so nothing will be sent.
  expect(screen.queryByText(/to request/)).toBeNull();
});
