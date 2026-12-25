// The Pull Requests list and chat's PR links reading the pull request metadata catalog: from
// IndexedDB at once, through 304s without blanking, without per-row reads or lookups of their
// own, and exactly as before with the flag off. The host transport is a fake.

import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const gate = vi.hoisted(() => ({
  on: false,
  scheduler: null as unknown,
  client: null as unknown,
  schedulerAsked: 0,
}));
vi.mock("@/lib/pullRequestMetadata/lifecycle", () => ({
  pullRequestMetadataEnabled: () => gate.on,
  pullRequestMetadataScheduler: () => {
    gate.schedulerAsked += 1;
    return gate.on ? gate.scheduler : null;
  },
  pullRequestMetadataClient: () => (gate.on ? gate.client : null),
}));
// The session's capability probe: a reload starts with it in flight, then it says what's served.
const route = vi.hoisted(() => ({
  decided: true,
  served: true,
  // The metadata capabilities served, where a test names them; else all of them.
  metadataCapabilities: null as Set<string> | null,
}));
vi.mock("@/pullRequestPage/pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  usePullRequestPageRoute: () =>
    !route.decided
      ? "loading"
      : route.served
        ? { route: "server", key: "k", served: new Set() }
        : null,
  usePullRequestCapabilityServed: (_sessionId: string, capability: string) =>
    route.decided &&
    route.served &&
    (route.metadataCapabilities?.has(capability) ??
      capability.startsWith("pull_request_metadata.")),
  usePullRequestMethodServed: (_sessionId: string, method: string) =>
    route.decided &&
    route.served &&
    (method === "lookupPullRequest" || method === "getPullRequestListStats"),
}));
const reads = vi.hoisted(() => ({ infoOptions: [] as unknown[], lookups: [] as string[] }));
vi.mock("@/newPullRequestPage/hooks/usePullRequests", async (importOriginal) => {
  const original = await importOriginal<typeof PullRequestsModule>();
  return {
    ...original,
    usePullRequestInfos: (...args: Parameters<typeof original.usePullRequestInfos>) => {
      reads.infoOptions.push(args[2]);
      return original.usePullRequestInfos(...args);
    },
  };
});
vi.mock("@/lib/hostPullRequestReads", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  readPullRequestLookupOnHost: async (_session: string, url: string) => {
    reads.lookups.push(url);
    return { url, number: 7, title: "From a lookup", state: "OPEN", is_draft: false };
  },
}));

import { PullRequestListField } from "@/gen/omnigent/api/workspace/v1alpha1/workspace_pb";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { createGitHubCooldowns } from "@/lib/githubCooldown";
import { createGitHubReadBudgets } from "@/lib/githubReadBudget";
import { PullRequestMetadataClient } from "@/lib/pullRequestMetadata/client";
import { usePullRequestMetadataSession } from "@/lib/pullRequestMetadata/react";
import { PullRequestMetadataScheduler } from "@/lib/pullRequestMetadata/scheduler";
import { setSessionHost } from "@/lib/sessionHost";
import type { Namespace } from "@/lib/pullRequestMetadata/store";
import {
  COLD_FILL_CAPABILITY,
  REVALIDATE_CAPABILITY,
  type ListStatsCall,
  type MetadataTransport,
} from "@/lib/pullRequestMetadata/transport";
import { useReferencedPullRequest } from "@/lib/pullRequestReferences/useReferencedPullRequest";
import type { PullRequestReferenceScopeValue } from "@/lib/pullRequestReferences/scope";
import type { PullRequestAssociation } from "@/newPullRequestPage/hooks/usePullRequests";
import type * as PullRequestsModule from "@/newPullRequestPage/hooks/usePullRequests";

import { usePullRequestListEntries } from "./usePullRequestListEntries";

const SESSION = "session-1";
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

class FakeTransport implements MetadataTransport {
  calls: ListStatsCall[] = [];
  answer: (call: ListStatsCall) => unknown = () => ({});
  serves = () => true;
  listStats = async (_sessionId: string, call: ListStatsCall) => {
    this.calls.push(structuredClone(call));
    return this.answer(call);
  };
}

function stamp(readAt: number) {
  return { read_at: readAt, host_id: "host-1", boot_id: "boot-1", per_row: true };
}

/** A catalog with an entry kept from an earlier visit, as IndexedDB holds it. */
async function keptEntry(fields: Record<string, unknown> = {}): Promise<void> {
  const earlier = new PullRequestMetadataClient({
    namespace: NAMESPACE,
    enabled: () => true,
    flushDelayMs: 0,
  });
  await earlier.ready;
  earlier.recordRead(READER, URL, {
    readAt: Date.now() - 1000,
    sentAt: Date.now() - 1000,
    // As a list's cold fill writes it: reviewers and their review states included.
    data: {
      title: "Kept title",
      state: "OPEN",
      isDraft: false,
      author: "author-user",
      requestedReviewers: [],
      reviews: [],
      ...fields,
    },
    fields: ["title", "state", "author", "reviewers", "reviews"],
    validators: [],
  });
  await earlier.flush();
  earlier.close();
}

/** The host's answer that every pull request in the call is unchanged: a 304 for each. */
function unchanged(call: ListStatsCall): unknown {
  return {
    object: "list",
    mode: "revalidate",
    data: call.prUrls.map((url) => ({
      url,
      status: "found",
      login: "active-user",
      account: "active",
      pull: { read_at: Date.now(), unchanged: true },
    })),
    pull_request_metadata: stamp(Date.now()),
  };
}

/** A kept entry with diff stats and a requested reviewer, as a list's reads write it. */
async function keptSizeAndReviewers(
  state: "OPEN" | "MERGED",
  reviewer = "reviewer-user",
): Promise<void> {
  const earlier = new PullRequestMetadataClient({
    namespace: NAMESPACE,
    enabled: () => true,
    flushDelayMs: 0,
  });
  await earlier.ready;
  earlier.recordRead(READER, URL, {
    readAt: Date.now() - 1000,
    sentAt: Date.now() - 1000,
    data: {
      title: "Kept title",
      state,
      isDraft: false,
      author: "author-user",
      requestedReviewers: [{ login: reviewer, kind: "user" }],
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
}

async function openCatalog(transport: FakeTransport, { loaded = true } = {}) {
  const client = new PullRequestMetadataClient({
    namespace: NAMESPACE,
    enabled: () => true,
    flushDelayMs: 0,
  });
  // A reload renders before IndexedDB answers: `loaded: false` leaves the load in flight.
  if (loaded) await client.ready;
  const scheduler = new PullRequestMetadataScheduler({
    client,
    transport,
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
  gate.client = client;
  gate.scheduler = scheduler;
  gate.on = true;
  return { client, scheduler };
}

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <QueryClientProvider client={queryClient}>
      <SidebarDataProvider>{children}</SidebarDataProvider>
    </QueryClientProvider>
  );
}

function renderList(
  options?: Parameters<typeof usePullRequestListEntries>[1],
  props: Partial<Parameters<typeof usePullRequestListEntries>[0]> = {},
) {
  return renderHook(
    () =>
      usePullRequestListEntries(
        {
          conversationId: SESSION,
          active: true,
          associations: [association],
          hostOffline: false,
          sandboxAsleep: false,
          onSelect: () => {},
          unlinkPending: false,
          managesSessionLinks: false,
          ...props,
        },
        options,
      ),
    { wrapper },
  );
}

/** The rows the list's last render read on their own. */
function readUrls(): string[] {
  const options = reads.infoOptions.at(-1) as { readUrls?: ReadonlySet<string> };
  return [...(options.readUrls ?? [])];
}

const scope = {
  hostSession: SESSION,
  budget: { admit: () => true },
} as unknown as PullRequestReferenceScopeValue;
const target = {
  provider: "github" as const,
  host: "github.com",
  repository: "acme/app",
  number: 7,
  url: URL,
};

/** Let coalesced passes, IndexedDB and answers settle. */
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
  gate.on = false;
  gate.schedulerAsked = 0;
  route.decided = true;
  route.served = true;
  route.metadataCapabilities = null;
  setSessionHost(SESSION, READER.hostId);
  reads.infoOptions = [];
  reads.lookups = [];
});

afterEach(() => {
  (gate.scheduler as PullRequestMetadataScheduler | null)?.close();
  (gate.client as PullRequestMetadataClient | null)?.close();
  gate.scheduler = null;
  gate.client = null;
  setSessionHost(SESSION, null);
  vi.useRealTimers();
});

describe("the Pull Requests list on the catalog", () => {
  it("paints a warm load from IndexedDB, with no host call and no per-row read", async () => {
    await keptEntry();
    const transport = new FakeTransport();
    await openCatalog(transport);

    const { result } = renderList();
    await settle();

    expect(result.current.rows[0].title).toBe("Kept title");
    expect(result.current.rows[0].author).toBe("author-user");
    expect(transport.calls).toEqual([]);
    // The row's own full read runs only for the rows the user works with: none here.
    const options = reads.infoOptions.at(-1) as { readUrls?: ReadonlySet<string> };
    expect([...(options.readUrls ?? [])]).toEqual([]);
  });

  it("keeps the row through a 304, never blanking it", async () => {
    await keptEntry();
    const transport = new FakeTransport();
    transport.answer = unchanged;
    await openCatalog(transport);
    const { result } = renderList();
    await settle();

    // Past one 15 minute confirmation interval.
    await settle(16 * 60_000);

    expect(transport.calls.length).toBeGreaterThan(0);
    expect(transport.calls[0].revalidate).toBe(true);
    expect(result.current.rows[0].title).toBe("Kept title");
  });

  it("reads a row the user rests on with one REST revalidation, asking no CI", async () => {
    await keptEntry();
    const transport = new FakeTransport();
    transport.answer = unchanged;
    await openCatalog(transport);
    const { result } = renderList();
    await settle();
    // Read a minute after load, as a kept row is: past that, a hover reads it.
    await settle(2 * 60_000);
    const before = transport.calls.length;

    act(() => result.current.hoverRow?.(URL));
    await settle(2000);

    const hovered = transport.calls.slice(before);
    expect(hovered).toHaveLength(1);
    expect(hovered[0].revalidate).toBe(true);
    expect(hovered[0].validators[URL]?.readCi).toBe(false);
  });

  it("takes no hovers while the list is inactive, with the flag off, or where the host serves only cold fills", async () => {
    const off = renderList();
    expect(off.result.current.hoverRow).toBeNull();
    off.unmount();

    await keptEntry();
    await openCatalog(new FakeTransport());
    const inactive = renderList(undefined, { active: false });
    await settle();
    expect(inactive.result.current.hoverRow).toBeNull();
    inactive.unmount();

    // The catalog serves the list's rows, but a rest's revalidation has nowhere to go.
    route.metadataCapabilities = new Set([COLD_FILL_CAPABILITY]);
    const coldFillOnly = renderList();
    await settle();
    expect(coldFillOnly.result.current.rows).toHaveLength(1);
    expect(coldFillOnly.result.current.hoverRow).toBeNull();
    coldFillOnly.unmount();

    route.metadataCapabilities = new Set([COLD_FILL_CAPABILITY, REVALIDATE_CAPABILITY]);
    const both = renderList();
    await settle();
    expect(both.result.current.hoverRow).not.toBeNull();
  });

  it("never reads a merged row again on its own", async () => {
    await keptEntry({ state: "MERGED" });
    const transport = new FakeTransport();
    await openCatalog(transport);
    const { result } = renderList();
    await settle();

    await settle(24 * 60 * 60_000);

    expect(result.current.rows[0].state).toBe("merged");
    expect(transport.calls).toEqual([]);
  });

  it.each(["OPEN", "MERGED"] as const)(
    "paints a %s row's diff stats and reviewers from IndexedDB while the host's capabilities load",
    async (state) => {
      await keptSizeAndReviewers(state);
      // A reload: the catalog is open and loaded, the capability probe hasn't answered yet.
      route.decided = false;
      const transport = new FakeTransport();
      await openCatalog(transport);

      const { result } = renderList();
      await settle();

      const row = result.current.rows[0];
      expect(row.stats?.additions).toBe(12);
      expect(row.stats?.deletions).toBe(3);
      expect(row.reviewers.map((reviewer) => reviewer.login)).toEqual(["reviewer-user"]);
      expect(transport.calls).toEqual([]);
      // A kept row isn't read on its own while the probe runs.
      const options = reads.infoOptions.at(-1) as { readUrls?: ReadonlySet<string> };
      expect([...(options.readUrls ?? [])]).toEqual([]);
    },
  );

  it("revalidates a kept row once the probe says the host serves the catalog", async () => {
    await keptSizeAndReviewers("OPEN");
    route.decided = false;
    const transport = new FakeTransport();
    transport.answer = unchanged;
    await openCatalog(transport);
    const { result, rerender } = renderList();
    await settle(2 * 60_000);
    expect(transport.calls).toEqual([]);

    route.decided = true;
    rerender();
    await settle(16 * 60_000);

    expect(transport.calls.length).toBeGreaterThan(0);
    expect(transport.calls.every((call) => call.revalidate)).toBe(true);
    expect(result.current.rows[0].stats?.additions).toBe(12);
  });

  it("reads as before once the probe says the host doesn't serve the catalog", async () => {
    await keptSizeAndReviewers("OPEN");
    route.decided = false;
    const transport = new FakeTransport();
    await openCatalog(transport);
    const { rerender } = renderList();
    await settle();

    route.served = false;
    route.decided = true;
    rerender();
    await settle();

    const options = reads.infoOptions.at(-1) as { readUrls?: unknown };
    // A list without a window reads every row, as with the flag off.
    expect(options.readUrls).toBeUndefined();
    expect(transport.calls).toEqual([]);
  });

  it("reads no row on its own while IndexedDB loads after a reload, then paints what it kept", async () => {
    await keptSizeAndReviewers("OPEN");
    route.decided = false;
    await openCatalog(new FakeTransport(), { loaded: false });

    const { result } = renderList();
    expect(readUrls()).toEqual([]);
    await settle();

    expect(result.current.rows[0].stats?.additions).toBe(12);
    // No render, before or after the load, read a row on its own.
    expect(
      reads.infoOptions.every(
        (options) => (options as { readUrls?: ReadonlySet<string> }).readUrls?.size === 0,
      ),
    ).toBe(true);
  });

  it("leaves what depends on the reading account blank until the host serves the catalog", async () => {
    // The account that read the entry is a requested reviewer: that's Needs you for it alone.
    await keptSizeAndReviewers("OPEN", READER.login);
    route.decided = false;
    const transport = new FakeTransport();
    transport.answer = unchanged;
    await openCatalog(transport);
    const { result, rerender } = renderList();
    await settle();

    expect(result.current.rows[0].reviewers.map((reviewer) => reviewer.login)).toEqual([
      READER.login,
    ]);
    expect(result.current.rows[0].needsYou).toBe(false);

    route.decided = true;
    rerender();
    await settle();

    expect(result.current.rows[0].needsYou).toBe(true);
  });

  it("keeps a selected kept row watch-only while the host's capabilities load", async () => {
    await keptSizeAndReviewers("OPEN");
    route.decided = false;
    const transport = new FakeTransport();
    await openCatalog(transport);

    const { result } = renderList({ readWindow: { visible: [URL], exceptions: [URL] } });
    await settle();

    expect(result.current.rows[0].stats?.additions).toBe(12);
    expect(readUrls()).toEqual([]);
    expect(transport.calls).toEqual([]);
  });

  it("doesn't paint what another host read after the session moved, and reads the row", async () => {
    await keptSizeAndReviewers("OPEN");
    setSessionHost(SESSION, "host-2");
    route.decided = false;
    await openCatalog(new FakeTransport());

    const { result } = renderList();
    await settle();

    expect(result.current.rows[0].stats).toBeUndefined();
    expect(result.current.rows[0].reviewers).toEqual([]);
    expect(readUrls()).toEqual([URL]);
  });

  it("doesn't listen for session host changes with the flag off", async () => {
    let renders = 0;
    renderHook(
      () => {
        renders += 1;
        return usePullRequestMetadataSession(SESSION, { paintWhileLoading: true });
      },
      { wrapper },
    );
    await settle();
    const before = renders;

    act(() => setSessionHost(SESSION, "host-2"));

    expect(renders).toBe(before);
  });

  it("keeps a row's want through the catalog's load and a session host change", async () => {
    await keptSizeAndReviewers("OPEN");
    const transport = new FakeTransport();
    // A pass that goes before the load stays in flight, so nothing else moves.
    transport.listStats = () => new Promise(() => {});
    const { client, scheduler } = await openCatalog(transport, { loaded: false });
    let subscribes = 0;
    let stops = 0;
    const subscribeTarget = client.subscribeTarget.bind(client);
    client.subscribeTarget = (...args) => {
      subscribes += 1;
      const stop = subscribeTarget(...args);
      return () => {
        stops += 1;
        stop();
      };
    };
    let wants = 0;
    let releases = 0;
    const want = scheduler.want.bind(scheduler);
    scheduler.want = (wanted, need) => {
      wants += 1;
      const release = want(wanted, need);
      return () => {
        releases += 1;
        release();
      };
    };

    renderList();
    await settle();
    act(() => setSessionHost(SESSION, "host-2"));
    await settle();

    expect(wants).toBe(1);
    expect(releases).toBe(0);
    expect(subscribes).toBe(1);
    expect(stops).toBe(0);
  });

  it("reads nothing for a hostless session until the probe answers, then reads every row", async () => {
    await keptSizeAndReviewers("OPEN");
    setSessionHost(SESSION, null);
    route.decided = false;
    await openCatalog(new FakeTransport());

    const { result, rerender } = renderList();
    await settle();

    expect(result.current.rows[0].stats).toBeUndefined();
    const probing = reads.infoOptions.at(-1) as { readUrls?: ReadonlySet<string> };
    expect(probing.readUrls).toBeInstanceOf(Set);
    expect([...(probing.readUrls ?? [])]).toEqual([]);

    route.served = false;
    route.decided = true;
    rerender();
    await settle();

    const answered = reads.infoOptions.at(-1) as { readUrls?: unknown };
    // A list without a window reads every row, as without the catalog.
    expect(answered.readUrls).toBeUndefined();
  });

  it("reads a hostless session's selected row only once the probe answers, and no other", async () => {
    await keptSizeAndReviewers("OPEN");
    setSessionHost(SESSION, null);
    route.decided = false;
    await openCatalog(new FakeTransport());

    const { result, rerender } = renderList({ readWindow: { visible: [], exceptions: [URL] } });
    await settle();
    expect(readUrls()).toEqual([]);

    route.served = false;
    route.decided = true;
    rerender();
    await settle();

    expect(result.current.rows[0].stats).toBeUndefined();
    // As without the catalog: the window's read targets, not every row.
    const options = reads.infoOptions.at(-1) as { readUrls?: ReadonlySet<string> };
    expect(options.readUrls).toBeInstanceOf(Set);
    expect([...(options.readUrls ?? [])]).toEqual([URL]);
  });

  it("reads exactly as before with the flag off: the per-row read, and no catalog", async () => {
    const { result } = renderList();
    await settle();

    const options = reads.infoOptions.at(-1) as { readUrls?: unknown; observedUrls?: unknown };
    // A list without a window reads every row, as before.
    expect(options.readUrls).toBeUndefined();
    expect(options.observedUrls).toBeUndefined();
    expect(gate.schedulerAsked).toBe(0);
    expect(result.current.rows[0].title).toBe("Stored title");
  });
});

describe("chat's PR links on the catalog", () => {
  it("update as soon as the list's answer records the PR, with no lookup of their own", async () => {
    const transport = new FakeTransport();
    // The link's own cold fill is still out when the list's answer lands.
    transport.answer = () => new Promise(() => {});
    const { client } = await openCatalog(transport);
    const { result } = renderHook(() => useReferencedPullRequest(target, scope, true), { wrapper });
    await settle();
    expect(result.current.status).toBe("loading");

    // The list's cold fill answers for the same PR.
    act(() => {
      client.recordRead(READER, URL, {
        readAt: Date.now(),
        sentAt: Date.now(),
        data: { title: "From the list", state: "OPEN", isDraft: false },
        fields: ["title", "state"],
      });
    });

    expect(result.current).toEqual({
      status: "found",
      pr: expect.objectContaining({ title: "From the list", state: "OPEN", url: URL }),
    });
    expect(reads.lookups).toEqual([]);
  });

  it("ask the catalog for title and state only", async () => {
    const transport = new FakeTransport();
    transport.answer = () => new Promise(() => {});
    await openCatalog(transport);
    renderHook(() => useReferencedPullRequest(target, scope, true), { wrapper });
    await settle();

    expect(transport.calls).toHaveLength(1);
    // State comes with every answer; the title is the only field asked for.
    expect(transport.calls[0].fields).toEqual([PullRequestListField.TITLE]);
  });

  it("look the PR up as before with the flag off", async () => {
    const { result } = renderHook(() => useReferencedPullRequest(target, scope, true), { wrapper });
    await settle();

    expect(reads.lookups).toEqual([URL]);
    expect(result.current).toEqual({
      status: "found",
      pr: expect.objectContaining({ title: "From a lookup" }),
    });
    expect(gate.schedulerAsked).toBe(0);
  });
});
