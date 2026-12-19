// The label picker's Recent group comes from this device, so it shows at once: while GitHub's
// list of the repository's labels loads, and when that list can't be read.

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import type * as HostModule from "@/lib/host";
import type * as IdentityModule from "@/lib/identity";
import {
  recentLabelsOwner,
  recordRecentLabels,
  resetRecentLabelsForTests,
} from "@/lib/recentLabels";
import type { PullRequestLabel } from "@/newPullRequestPage/hooks/usePullRequests";
import { PullRequestLabels } from "./PullRequestLabels";

vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);
// Recent labels are kept for a signed-in user on a known server.
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => "user-1",
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => "https://server-a.example.com",
}));

const PR_URL = "https://github.com/acme/app/pull/7";
const LABELS_PATH = "/v1/sessions/conv_1/resources/github/labels";
const bug: PullRequestLabel = { name: "bug", color: "d73a4a", description: null };

/** Stub fetch: the repository's label list answers `repoLabels`. */
function stubFetch(repoLabels: () => Response | Promise<Response>) {
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) =>
      new URL(String(input), "http://localhost").pathname === LABELS_PATH
        ? Promise.resolve(repoLabels())
        : Promise.resolve(new Response("{}", { status: 404 })),
    ),
  );
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

function renderLabels(labels: PullRequestLabel[], prUrl = PR_URL) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <PullRequestLabels conversationId="conv_1" prUrl={prUrl} labels={labels} editable />
    </QueryClientProvider>,
  );
}

const APP = { host: "github.com", repository: "acme/app" };
const automerge: PullRequestLabel = { name: "automerge", color: "c2e0c6", description: null };

afterEach(() => {
  vi.unstubAllGlobals();
  resetRecentLabelsForTests();
  window.localStorage.clear();
});

function openPicker() {
  fireEvent.click(screen.getByRole("button", { name: "Edit labels" }));
}

it("shows a label added before under Recent while GitHub's list still loads", async () => {
  recordRecentLabels(APP, [automerge], recentLabelsOwner());
  // GitHub's list of the repository's labels never answers.
  stubFetch(() => new Promise<Response>(() => {}));
  renderLabels([bug]);
  openPicker();

  const recent = await screen.findByRole("group", { name: "Recent" });
  expect(within(recent).getByRole("option", { name: /^automerge/ })).toBeVisible();
  expect(screen.getByText("Loading the rest of the labels…")).toHaveAttribute("role", "status");
});

it("shows Recent for a repository on a GitHub Enterprise host", async () => {
  // A host the app doesn't know by name still keeps its repositories' recent labels.
  recordRecentLabels(
    { host: "git.example.com", repository: "acme/app" },
    [automerge],
    recentLabelsOwner(),
  );
  stubFetch(() => new Promise<Response>(() => {}));
  renderLabels([bug], "https://git.example.com/acme/app/pull/7");
  openPicker();

  const recent = await screen.findByRole("group", { name: "Recent" });
  expect(within(recent).getByRole("option", { name: /^automerge/ })).toBeVisible();
});

it("says only Loading labels… with nothing added before", async () => {
  stubFetch(() => new Promise<Response>(() => {}));
  renderLabels([bug]);
  openPicker();

  expect(await screen.findByText("Loading labels…")).toHaveAttribute("role", "status");
  expect(screen.queryByRole("group", { name: "Recent" })).toBeNull();
});

it("keeps Recent usable when GitHub's list can't be read", async () => {
  recordRecentLabels(APP, [automerge], recentLabelsOwner());
  stubFetch(() => json({ detail: "GitHub is unavailable" }, 502));
  renderLabels([bug]);
  openPicker();

  expect(await screen.findByRole("alert")).toBeVisible();
  const recent = screen.getByRole("group", { name: "Recent" });
  fireEvent.click(within(recent).getByRole("option", { name: /^automerge/ }));
  expect(within(recent).getByRole("option", { name: /^automerge/ })).toHaveAttribute(
    "aria-checked",
    "true",
  );
});

it("keeps the recent label highlighted by the keyboard once GitHub's list arrives", async () => {
  const docs: PullRequestLabel = { name: "docs", color: "eeeeee", description: null };
  // Most recent first: automerge, then bug.
  recordRecentLabels(APP, [bug, automerge], recentLabelsOwner());
  let answer!: (response: Response) => void;
  stubFetch(
    () =>
      new Promise<Response>((resolve) => {
        answer = resolve;
      }),
  );
  renderLabels([]);
  openPicker();
  const recent = await screen.findByRole("group", { name: "Recent" });
  const input = screen.getByPlaceholderText("Filter labels…");
  act(() => input.focus());
  const bugOption = () => within(recent).getByRole("option", { name: /^bug/ });
  await waitFor(() =>
    expect(within(recent).getByRole("option", { name: /^automerge/ })).toHaveAttribute(
      "aria-selected",
      "true",
    ),
  );
  fireEvent.keyDown(input, { key: "ArrowDown" });
  await waitFor(() => expect(bugOption()).toHaveAttribute("aria-selected", "true"));

  await act(async () =>
    answer(json({ object: "list", data: [automerge, bug, docs], has_more: false })),
  );
  await waitFor(() => expect(screen.queryByText("Loading the rest of the labels…")).toBeNull());
  expect(bugOption()).toHaveAttribute("aria-selected", "true");
  fireEvent.keyDown(input, { key: "Enter" });
  expect(bugOption()).toHaveAttribute("aria-checked", "true");
  expect(within(recent).getByRole("option", { name: /^automerge/ })).toHaveAttribute(
    "aria-checked",
    "false",
  );
});
