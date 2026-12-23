// The real Pull Requests page through a reload with the pull request metadata catalog on: the
// page, its rows and their Diff and Reviewers cells, over a kept entry in fake-indexeddb.

import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const gate = vi.hoisted(() => ({ client: null as unknown, scheduler: null as unknown }));
vi.mock("@/lib/pullRequestMetadata/lifecycle", () => ({
  pullRequestMetadataEnabled: () => true,
  pullRequestMetadataScheduler: () => gate.scheduler,
  pullRequestMetadataClient: () => gate.client,
}));
// A reload: the session's capability probe hasn't answered, until a test says it has.
const route = vi.hoisted(() => ({ decided: false }));
vi.mock("@/pullRequestPage/pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  // Once it answers, the host doesn't serve the catalog.
  usePullRequestPageRoute: () => (route.decided ? null : "loading"),
  usePullRequestCapabilityServed: () => false,
  usePullRequestMethodServed: () => false,
}));
// Every row drawn, as jsdom has no layout for the list's window.
vi.mock("@/hooks/useDesktopFeatureFlag", async () =>
  (await import("@/test/desktopFeatureFlagMock")).desktopFeatureFlagModule((name, fallback) => ({
    value: name === "pull-request-list-pages" ? false : fallback,
    resolved: true,
  })),
);
const reads = vi.hoisted(() => ({ listStats: 0, readUrls: [] as unknown[] }));
// Each render's per-row reads: which rows the list asked to read on their own.
vi.mock("@/newPullRequestPage/hooks/usePullRequests", async (importOriginal) => {
  const original = await importOriginal<typeof PullRequestsModule>();
  return {
    ...original,
    usePullRequestInfos: (...args: Parameters<typeof original.usePullRequestInfos>) => {
      reads.readUrls.push(args[2]?.readUrls);
      return original.usePullRequestInfos(...args);
    },
  };
});

import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { createGitHubCooldowns } from "@/lib/githubCooldown";
import { createGitHubReadBudgets } from "@/lib/githubReadBudget";
import { PullRequestMetadataClient } from "@/lib/pullRequestMetadata/client";
import { PullRequestMetadataScheduler } from "@/lib/pullRequestMetadata/scheduler";
import type { Namespace } from "@/lib/pullRequestMetadata/store";
import { setSessionHost } from "@/lib/sessionHost";
import type { PullRequestAssociation } from "@/newPullRequestPage/hooks/usePullRequests";
import type * as PullRequestsModule from "@/newPullRequestPage/hooks/usePullRequests";

import { PullRequestListPage } from "./PullRequestListPage";

const SESSION = "session-1";
// A session whose snapshot hasn't been read yet, and one whose snapshot names no host.
const UNREAD_SESSION = "session-not-read-yet";
const HOSTLESS_SESSION = "session-hostless";
const URL = "https://github.com/acme/app/pull/7";
const SCOPE = JSON.stringify(["https://omnigent.example.com", "/api"]);
const NAMESPACE: Namespace = {
  id: JSON.stringify(["v1", SCOPE, "user-1"]),
  scope: SCOPE,
  userId: "user-1",
};
const READER = {
  sessionId: SESSION,
  hostId: "host-1",
  githubHost: "github.com",
  login: "active-user",
};
const association = {
  url: URL,
  host: "github.com",
  repository: "acme/app",
  number: 7,
  relationship: "created",
  title: "Stored title",
} as unknown as PullRequestAssociation;

function newClient() {
  return new PullRequestMetadataClient({
    namespace: NAMESPACE,
    enabled: () => true,
    flushDelayMs: 0,
  });
}

async function settle(ms = 400): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
    // IndexedDB answers on macrotasks: let a few dozen run in turn.
    await Array.from({ length: 30 }).reduce<Promise<void>>(
      (previous) =>
        previous.then(
          () =>
            new Promise((resolve) => {
              setImmediate(resolve);
            }),
        ),
      Promise.resolve(),
    );
  });
}

beforeEach(() => {
  globalThis.indexedDB = new IDBFactory();
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  vi.setSystemTime(1_700_000_000_000);
  setSessionHost(SESSION, READER.hostId);
  reads.listStats = 0;
  reads.readUrls = [];
  route.decided = false;
});

afterEach(() => {
  (gate.scheduler as PullRequestMetadataScheduler | null)?.close();
  (gate.client as PullRequestMetadataClient | null)?.close();
  gate.scheduler = null;
  gate.client = null;
  for (const sessionId of [SESSION, UNREAD_SESSION, HOSTLESS_SESSION])
    setSessionHost(sessionId, null);
  vi.restoreAllMocks();
  vi.useRealTimers();
});

/** A kept entry, then a reload: a new catalog still loading, and the real page rendered. */
async function reloadWithKeptEntry(state: "OPEN" | "MERGED", sessionId = SESSION) {
  const reader = { ...READER, sessionId };
  const earlier = newClient();
  await earlier.ready;
  earlier.recordRead(reader, URL, {
    readAt: Date.now() - 1000,
    sentAt: Date.now() - 1000,
    data: {
      title: "Kept title",
      state,
      isDraft: false,
      author: "author-user",
      requestedReviewers: [{ login: "reviewer-user", kind: "user" }],
      reviews: [],
      additions: 12,
      deletions: 3,
      changedFiles: 2,
    },
    fields: ["title", "state", "author", "reviewers", "reviews", "size"],
    validators: [],
  });
  await earlier.flush();
  earlier.close();
  // The reload: a new catalog whose IndexedDB load is still in flight at first render.
  const client = newClient();
  gate.client = client;
  gate.scheduler = new PullRequestMetadataScheduler({
    client,
    transport: {
      serves: () => false,
      listStats: async () => {
        reads.listStats += 1;
        return new Promise(() => {});
      },
    },
    enabled: () => true,
    locks: null,
    activity: { current: () => ({ visible: true, idleMs: 0 }), subscribe: () => () => {} },
    pacers: {
      budgets: createGitHubReadBudgets(),
      cooldowns: createGitHubCooldowns(),
      focus: { paused: () => false, subscribe: () => () => {} },
      now: () => Date.now(),
    },
  });
  // No request reaches the network; afterEach restores fetch.
  vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = () => (
    <QueryClientProvider client={queryClient}>
      <SidebarDataProvider>
        <TooltipProvider>
          <PullRequestListPage
            conversationId={sessionId}
            active
            associations={[association]}
            hostOffline={false}
            sandboxAsleep={false}
            onSelect={() => {}}
            onUnlink={() => {}}
            unlinkPending={false}
          />
        </TooltipProvider>
      </SidebarDataProvider>
    </QueryClientProvider>
  );
  const view = render(tree());
  return { view, tree };
}

/** Whether a render asked any row to read on its own. */
function readsAnyRow(urls: unknown): boolean {
  return urls === undefined || (urls as ReadonlySet<string>).size > 0;
}

it.each(["OPEN", "MERGED"] as const)(
  "paints a kept %s row's Diff and Reviewers on the real page before any host answer",
  async (state) => {
    const { view } = await reloadWithKeptEntry(state);
    await settle();

    const row = view.container.querySelector(`[data-pull-request-row="${URL}"]`);
    expect(row?.querySelector(".pr-list-cell-diff")?.textContent).toContain("+12");
    expect(row?.querySelector(".pr-list-cell-reviewers")?.innerHTML).toContain("reviewer-user");
    expect(reads.listStats).toBe(0);
    expect(reads.readUrls.some(readsAnyRow)).toBe(false);
  },
);

it("reads no row on its own on a reload until the session's snapshot names its host", async () => {
  // A reload: this session's snapshot hasn't been read yet, so its host isn't known.
  const { view } = await reloadWithKeptEntry("OPEN", UNREAD_SESSION);
  await settle();
  expect(reads.readUrls.some(readsAnyRow)).toBe(false);

  act(() => setSessionHost(UNREAD_SESSION, READER.hostId));
  await settle();

  // No render, before or after the snapshot, asked a row to read on its own.
  expect(reads.readUrls.some(readsAnyRow)).toBe(false);
  const row = view.container.querySelector(`[data-pull-request-row="${URL}"]`);
  expect(row?.querySelector(".pr-list-cell-diff")?.textContent).toContain("+12");
});

it("reads nothing for a hostless session while the probe runs, then reads rows once it answers", async () => {
  // The session's snapshot names no host.
  setSessionHost(HOSTLESS_SESSION, null);
  const { view, tree } = await reloadWithKeptEntry("OPEN", HOSTLESS_SESSION);
  await settle();
  expect(reads.readUrls.some(readsAnyRow)).toBe(false);

  // The probe answers: this host doesn't serve the catalog, so rows read as without it.
  route.decided = true;
  view.rerender(tree());
  await settle();

  expect(readsAnyRow(reads.readUrls.at(-1))).toBe(true);
});
