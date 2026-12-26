import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PullRequestListField } from "@/gen/omnigent/api/workspace/v1alpha1/workspace_pb";

import { PullRequestMetadataClient } from "./client";
import type { ChannelFactory, LeaderLocks, SchedulerChannel } from "./leadership";
import type { Activity } from "./pacing";
import { createGitHubCooldowns, githubCooldownKey } from "@/lib/githubCooldown";
import { createGitHubReadBudgets } from "@/lib/githubReadBudget";
import type { AutomaticReadPacers } from "@/lib/githubAutomaticReads";

import { DUE_STEP_MS, IDLE_AFTER_MS } from "./pacing";
import {
  CALLS_PER_READER_PER_MINUTE,
  COALESCE_MS,
  PullRequestMetadataScheduler,
  type ActivitySource,
  type Target,
} from "./scheduler";
import type { Namespace } from "./store";
import { GROUP_FIELDS } from "./types";
import {
  COLD_FILL_CAPABILITY,
  REVALIDATE_CAPABILITY,
  type ListStatsCall,
  type MetadataTransport,
} from "./transport";

const SESSION = "conv_1";
const GITHUB = "github.com";
const URL = "https://github.com/example-org/example-repo/pull/7";
const HEAD = "a".repeat(40);
const SCOPE = JSON.stringify(["https://omnigent.example.com", "/api"]);
const NAMESPACE: Namespace = {
  id: JSON.stringify(["v1", SCOPE, "user-1"]),
  scope: SCOPE,
  userId: "user-1",
};
const TARGET: Target = { sessionId: SESSION, githubHost: GITHUB, url: URL };
const VISIBLE = { fields: ["title", "state", "ci"] as const, visibility: "visible" as const };
/** How long an open pull request with settled CI waits between confirmations. */
const CONFIRM_MS = 15 * 60_000;

function urlOf(number: number): string {
  return `https://github.com/example-org/example-repo/pull/${number}`;
}

type Row = Record<string, unknown>;

function stamp(readAt: number, bootId = "boot-1", hostId = "host-1") {
  return { read_at: readAt, host_id: hostId, boot_id: bootId, per_row: true };
}

function coldRow(url: string, readAt: number, fields: Row = {}, login = "active-user"): Row {
  const number = Number(url.split("/").pop());
  return {
    url,
    status: "found",
    login,
    account: "active",
    read_at: readAt,
    fields: {
      url,
      repository: "example-org/example-repo",
      number,
      state: "OPEN",
      is_draft: false,
      updated_at: new Date(Date.now()).toISOString(),
      head_sha: HEAD,
      ci: "passing",
      ci_head_sha: HEAD,
      title: `Pull request ${number}`,
      ...fields,
    },
  };
}

/** A host whose answers each test writes; every call is kept. */
class FakeTransport implements MetadataTransport {
  calls: { sessionId: string; call: ListStatsCall }[] = [];
  capabilities = new Set([COLD_FILL_CAPABILITY, REVALIDATE_CAPABILITY]);
  answer: (call: ListStatsCall, index: number) => unknown = (call) => this.coldFill(call, 1000);

  serves = (_sessionId: string, capability: string) => this.capabilities.has(capability);

  listStats = async (sessionId: string, call: ListStatsCall) => {
    this.calls.push({ sessionId, call: structuredClone(call) });
    return this.answer(call, this.calls.length - 1);
  };

  coldFill(call: ListStatsCall, readAt: number, fields: Row = {}): unknown {
    return {
      object: "list",
      mode: "cold_fill",
      data: call.prUrls.map((url) => coldRow(url, readAt, fields)),
      pull_request_metadata: stamp(readAt),
    };
  }
}

/** Web Locks for tabs in one test: a lock is held until released. */
function fakeLocks(): LeaderLocks {
  const held = new Set<string>();
  return {
    tryAcquire: async (name) => {
      if (held.has(name)) return null;
      held.add(name);
      return () => held.delete(name);
    },
  };
}

/** A BroadcastChannel among tabs in one test: messages reach the other tabs, later. */
function fakeChannels(): (name: string) => SchedulerChannel {
  const open = new Set<SchedulerChannel>();
  return () => {
    const channel: SchedulerChannel = {
      onmessage: null,
      postMessage: (message) => {
        for (const other of open)
          if (other !== channel)
            queueMicrotask(() => other.onmessage?.({ data: structuredClone(message) }));
      },
      close: () => open.delete(channel),
    };
    open.add(channel);
    return channel;
  };
}

class FakeActivity implements ActivitySource {
  state: Activity = { visible: true, idleMs: 0 };
  private readonly listeners = new Set<() => void>();
  current = () => this.state;
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };
  set(state: Partial<Activity>): void {
    this.state = { ...this.state, ...state };
    for (const listener of this.listeners) listener();
  }
}

/** Run `step` `times` times, each after the last has settled. */
function repeat(times: number, step: (index: number) => Promise<void>): Promise<void> {
  return Array.from({ length: times }, (_, index) => index).reduce<Promise<void>>(
    (previous, index) => previous.then(() => step(index)),
    Promise.resolve(),
  );
}

/** Let microtasks, IndexedDB and channel messages run, without moving the fake clock. */
function flush(): Promise<void> {
  return repeat(
    30,
    () =>
      new Promise((resolve) => {
        setImmediate(resolve);
      }),
  );
}

/** Let the scheduler's coalesced pass run, and what it sends settle. */
async function settle(): Promise<void> {
  await flush();
  await vi.advanceTimersByTimeAsync(COALESCE_MS + 10);
  await flush();
}

/**
 * Move the fake clock in steps, letting IndexedDB and messages run between them: a pass that
 * reserves its slot in IndexedDB finishes before the clock moves on.
 */
function advance(ms: number, step = Math.max(1000, Math.ceil(ms / 120))): Promise<void> {
  return repeat(Math.ceil(ms / step), async (index) => {
    await vi.advanceTimersByTimeAsync(Math.min(step, ms - index * step));
    await flush();
  });
}

/** The app's pacers, fresh for one tab: no budget or cooldown, and a focus pause tests set. */
function testPacers() {
  let paused = false;
  const focusListeners = new Set<() => void>();
  const pacers: AutomaticReadPacers = {
    budgets: createGitHubReadBudgets(),
    cooldowns: createGitHubCooldowns(),
    focus: {
      paused: () => paused,
      subscribe: (listener) => {
        focusListeners.add(listener);
        return () => focusListeners.delete(listener);
      },
    },
    now: () => Date.now(),
  };
  const setPaused = (next: boolean) => {
    paused = next;
    for (const listener of focusListeners) listener();
  };
  return { pacers, setPaused };
}

const opened: { close: () => void }[] = [];

async function tab(
  options: {
    transport?: FakeTransport;
    enabled?: () => boolean;
    persistent?: boolean;
    locks?: LeaderLocks | null;
    channel?: ChannelFactory;
    activity?: FakeActivity;
    tabId?: string;
    pacers?: AutomaticReadPacers;
  } = {},
) {
  // Tabs that elect a leader keep a catalog: a memory-only one runs alone.
  const persistent = options.persistent ?? !!options.locks;
  const client = new PullRequestMetadataClient({
    namespace: persistent ? NAMESPACE : null,
    enabled: () => true,
    flushDelayMs: 0,
  });
  await client.ready;
  const transport = options.transport ?? new FakeTransport();
  const activity = options.activity ?? new FakeActivity();
  const scheduler = new PullRequestMetadataScheduler({
    client,
    transport,
    enabled: options.enabled ?? (() => true),
    activity,
    locks: options.locks ?? null,
    channel: options.channel,
    tabId: options.tabId,
    pacers: options.pacers ?? testPacers().pacers,
  });
  opened.push(scheduler, client);
  return { client, transport, scheduler, activity };
}

function entryOf(client: PullRequestMetadataClient, url = URL) {
  return client.lookup(SESSION, GITHUB, url);
}

beforeEach(() => {
  globalThis.indexedDB = new IDBFactory();
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  vi.setSystemTime(1_700_000_000_000);
});

afterEach(() => {
  for (const item of opened.splice(0)) item.close();
  vi.useRealTimers();
});

describe("the gate", () => {
  it("sends nothing while the flag is off", async () => {
    const { scheduler, transport } = await tab({ enabled: () => false });

    scheduler.want(TARGET, VISIBLE);
    scheduler.prefetch(TARGET, ["title"]);
    void scheduler.refresh([TARGET]);
    await settle();
    await advance(10 * 60_000);

    expect(transport.calls).toEqual([]);
  });
});

describe("capabilities", () => {
  it("sends nothing to a host that lists neither mode", async () => {
    const transport = new FakeTransport();
    transport.capabilities.clear();
    const { scheduler } = await tab({ transport });

    scheduler.want(TARGET, VISIBLE);
    await settle();

    expect(transport.calls).toEqual([]);
  });

  it("cold-fills with fields only where the host lists cold_fill.v1", async () => {
    const transport = new FakeTransport();
    transport.capabilities = new Set([REVALIDATE_CAPABILITY]);
    const { scheduler, client } = await tab({ transport });
    scheduler.want(TARGET, { fields: ["title", "labels"], visibility: "visible" });
    await settle();
    expect(transport.calls).toEqual([]);

    transport.capabilities.add(COLD_FILL_CAPABILITY);
    scheduler.want(TARGET, { fields: ["title", "labels"], visibility: "visible" });
    await settle();

    expect(transport.calls).toHaveLength(1);
    const { call } = transport.calls[0];
    expect(call.revalidate).toBe(false);
    expect(call.fields).toEqual([PullRequestListField.TITLE, PullRequestListField.LABELS]);
    expect(entryOf(client)?.data.title).toBe("Pull request 7");
  });

  it("revalidates a seen entry only where the host lists revalidate.v1", async () => {
    const transport = new FakeTransport();
    const { scheduler } = await tab({ transport });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    transport.capabilities.delete(REVALIDATE_CAPABILITY);

    await advance(10 * 60_000);

    expect(transport.calls).toHaveLength(1);
  });
});

/** A revalidation answer: each row's pull group as `pull`, its CI if read, and the call's read_at. */
function revalidation(
  call: ListStatsCall,
  readAt: number,
  pull: (url: string) => Row,
  ci?: (url: string) => Row,
): Row {
  return {
    object: "list",
    mode: "revalidate",
    data: call.prUrls.map((url) => ({
      url,
      status: "found",
      login: "active-user",
      account: "active",
      pull: { read_at: readAt, ...pull(url) },
      ...(ci ? { ci: { head_sha: HEAD, ...ci(url) } } : {}),
    })),
    pull_request_metadata: stamp(readAt),
  };
}

function pullFields(url: string, title: string): Row {
  return {
    url,
    title,
    state: "OPEN",
    is_draft: false,
    head_sha: HEAD,
    base_ref: "main",
    labels: [{ name: "bug", color: "d73a4a" }],
    labels_truncated: false,
    requested_reviewers: [],
    requested_teams: [],
    reviewers_truncated: false,
    author: "author-user",
    additions: 1,
    deletions: 1,
    changed_files: 1,
    updated_at: new Date(Date.now()).toISOString(),
  };
}

describe("revalidation", () => {
  it("sends its ETags, and a 304 confirms the values its 200 brought", async () => {
    const transport = new FakeTransport();
    transport.answer = (call, index) =>
      index === 0
        ? revalidation(call, 1000, (url) => ({
            etag: 'W/"one"',
            fields: pullFields(url, "From the 200"),
          }))
        : revalidation(call, 2000, () => ({ unchanged: true }));
    const { scheduler, client } = await tab({ transport });
    // Seed the entry as a cold fill would have, so the first call is a revalidation.
    client.recordRead(
      { sessionId: SESSION, hostId: "host-1", githubHost: GITHUB, login: "active-user" },
      URL,
      {
        readAt: 500,
        data: { title: "Seeded", state: "OPEN", isDraft: false },
        fields: ["title", "state"],
      },
    );
    scheduler.want(TARGET, VISIBLE);
    await settle();

    expect(transport.calls[0].call.revalidate).toBe(true);
    expect(transport.calls[0].call.validators[URL].pull).toBe("");
    expect(entryOf(client)?.validators.pull).toEqual({
      group: "pull",
      etag: 'W/"one"',
      readAt: 1000,
    });

    await advance(DUE_STEP_MS + CONFIRM_MS);

    expect(transport.calls).toHaveLength(2);
    expect(transport.calls[1].call.validators[URL].pull).toBe('W/"one"');
    const entry = entryOf(client);
    expect(entry?.data.title).toBe("From the 200");
    expect(entry?.setAt.title?.readAt).toBe(2000);
    expect(entry?.confirmedAt.pull).toBe(2000);
  });
});

describe("CI", () => {
  const READER = { sessionId: SESSION, hostId: "host-1", githubHost: GITHUB, login: "active-user" };

  it("is read again after a retarget, and asked for until a read the host held back lands", async () => {
    const transport = new FakeTransport();
    transport.answer = (call, index) => {
      // The pull's 200 moves it to release; the host's CI read for the new base is held back.
      if (index === 0)
        return revalidation(
          call,
          1000,
          (url) => ({
            etag: 'W/"one"',
            fields: { ...pullFields(url, "Retargeted"), base_ref: "release" },
          }),
          () => ({ reason: "base_changed", deferred: true }),
        );
      if (index === 1)
        return revalidation(
          call,
          2000,
          () => ({ unchanged: true }),
          () => ({ reason: "asked", read_at: 2001, state: "failing" }),
        );
      // Later probes answer CI only when asked for it, as the host does.
      return revalidation(
        call,
        3000 + index,
        () => ({ unchanged: true }),
        call.validators[URL]?.readCi
          ? () => ({ reason: "asked", read_at: 3001 + index, state: "failing" })
          : undefined,
      );
    };
    const { scheduler, client } = await tab({ transport });
    client.recordRead(READER, URL, {
      readAt: 500,
      data: {
        title: "Seeded",
        state: "OPEN",
        isDraft: false,
        headSha: HEAD,
        baseRef: "main",
        ci: { rollup: "passing", headSha: HEAD, source: "graphql" },
        updatedAt: Date.now(),
      },
      fields: ["title", "state", "refs", "ci", "updatedAt"],
    });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    expect(transport.calls[0].call.validators[URL]).toEqual({
      pull: "",
      headSha: HEAD,
      baseRef: "main",
      readCi: true,
    });
    expect(entryOf(client)?.data.ci?.rollup).toBe("passing");

    // The deferred read stood for nothing: the next confirmation, behind the pull's 304, asks
    // for CI against the new base, and records what GraphQL says.
    await advance(DUE_STEP_MS + CONFIRM_MS);
    expect(transport.calls[1].call.validators[URL]).toEqual({
      pull: 'W/"one"',
      headSha: HEAD,
      baseRef: "release",
      readCi: true,
    });
    expect(entryOf(client)?.data.ci).toEqual({
      rollup: "failing",
      headSha: HEAD,
      source: "graphql",
    });

    // Settled and just read: the one after doesn't ask.
    await advance(DUE_STEP_MS + CONFIRM_MS);
    expect(transport.calls).toHaveLength(3);
    expect(transport.calls[2].call.validators[URL].readCi).toBe(false);

    // Settled CI is read again once it hasn't been asked about for 30 minutes.
    await advance(CONFIRM_MS + DUE_STEP_MS);
    const asks = transport.calls.slice(3).map(({ call }) => call.validators[URL].readCi);
    expect(asks.filter(Boolean)).toHaveLength(1);
  });
});

describe("CI owed", () => {
  const READER = { sessionId: SESSION, hostId: "host-1", githubHost: GITHUB, login: "active-user" };

  it("is asked for again after a deferred read, even when the next answer is a 304 with no CI", async () => {
    const transport = new FakeTransport();
    transport.answer = (call, index) => {
      if (index === 0)
        return revalidation(
          call,
          1000,
          () => ({ unchanged: true }),
          () => ({ reason: "asked", deferred: true }),
        );
      if (index === 3)
        return revalidation(
          call,
          4000,
          () => ({ unchanged: true }),
          () => ({ reason: "asked", read_at: 4001, state: "passing" }),
        );
      // A 304 for the pull, and no CI in the answer at all.
      return revalidation(call, 1000 + 1000 * index, () => ({ unchanged: true }));
    };
    const { scheduler, client } = await tab({ transport });
    client.recordRead(READER, URL, {
      readAt: 500,
      data: {
        title: "Seeded",
        state: "OPEN",
        isDraft: false,
        headSha: HEAD,
        baseRef: "main",
        ci: { rollup: "passing", headSha: HEAD, source: "graphql" },
        updatedAt: Date.now(),
      },
      fields: ["title", "state", "refs", "ci", "updatedAt"],
    });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    await advance(3 * (DUE_STEP_MS + CONFIRM_MS));
    await advance(DUE_STEP_MS + CONFIRM_MS);

    const asks = transport.calls.map(({ call }) => call.validators[URL].readCi);
    // Deferred, then two 304s with no CI: still owed each time. Read at last, then settled.
    expect(asks.slice(0, 5)).toEqual([true, true, true, true, false]);
  });

  it.each([
    [
      "the call throws",
      () => {
        throw new Error("the host went away");
      },
    ],
    [
      "the answer leaves the row out",
      () => ({
        object: "list",
        mode: "revalidate",
        data: [],
        pull_request_metadata: stamp(1000),
      }),
    ],
  ])("is asked for again when %s", async (_name, first) => {
    const transport = new FakeTransport();
    transport.answer = (call, index) =>
      index === 0
        ? (first as (call: ListStatsCall) => unknown)(call)
        : revalidation(
            call,
            1000 + 1000 * index,
            () => ({ unchanged: true }),
            () => ({ reason: "asked", read_at: 1001 + 1000 * index, state: "passing" }),
          );
    const { scheduler, client } = await tab({ transport });
    client.recordRead(READER, URL, {
      readAt: 500,
      data: {
        title: "Seeded",
        state: "OPEN",
        isDraft: false,
        headSha: HEAD,
        baseRef: "main",
        ci: { rollup: "passing", headSha: HEAD, source: "graphql" },
        updatedAt: Date.now(),
      },
      fields: ["title", "state", "refs", "ci", "updatedAt"],
    });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    await advance(DUE_STEP_MS + CONFIRM_MS);

    const asks = transport.calls.map(({ call }) => call.validators[URL].readCi);
    expect(asks.slice(0, 2)).toEqual([true, true]);
  });
});

describe("review states", () => {
  const READER = { sessionId: SESSION, hostId: "host-1", githubHost: GITHUB, login: "active-user" };
  const WITH_REVIEWS = {
    fields: ["title", "reviewers", "reviews"] as const,
    visibility: "visible" as const,
  };

  async function shown(
    transport: FakeTransport,
    requestedReviewers: { login: string; kind: "user" | "team" }[] = [
      { login: "reviewer-user", kind: "user" },
    ],
    /** When the kept review states were read, on the host's clock. */
    readAt = 500,
  ) {
    const shownTab = await tab({ transport });
    shownTab.client.recordRead(READER, URL, {
      readAt,
      data: {
        title: "Seeded",
        state: "OPEN",
        isDraft: false,
        headSha: HEAD,
        baseRef: "main",
        ci: { rollup: "passing", headSha: HEAD, source: "graphql" },
        requestedReviewers,
        reviews: [],
        updatedAt: Date.now(),
      },
      fields: ["title", "state", "refs", "ci", "reviewers", "reviews", "updatedAt"],
    });
    shownTab.scheduler.want(TARGET, WITH_REVIEWS);
    await settle();
    return shownTab;
  }

  it("aren't read again on a schedule while the pull request doesn't change", async () => {
    const transport = new FakeTransport();
    transport.answer = (call) =>
      call.revalidate
        ? revalidation(call, Date.now(), () => ({ unchanged: true }))
        : transport.coldFill(call, Date.now());
    await shown(transport, undefined, Date.now());

    await advance(55 * 60_000);

    expect(transport.calls.length).toBeGreaterThanOrEqual(3);
    expect(coldFills(transport)).toBe(0);
  });

  it("are read again within the hour, even when nothing says they changed", async () => {
    const transport = new FakeTransport();
    transport.answer = (call) =>
      call.revalidate
        ? revalidation(call, Date.now(), () => ({ unchanged: true }))
        : transport.coldFill(call, Date.now(), { reviews: [] });
    // Kept from before this tab: an hour after it starts showing them, they're read again.
    await shown(transport, undefined, Date.now());
    await advance(60 * 60_000 + 2 * DUE_STEP_MS);
    expect(coldFills(transport)).toBe(1);

    // And an hour after that read.
    await advance(59 * 60_000);
    expect(coldFills(transport)).toBe(1);
    await advance(60_000 + 2 * DUE_STEP_MS);
    expect(coldFills(transport)).toBe(2);
  });

  it("stay owed when the call sent for them no longer asks for them", async () => {
    const transport = new FakeTransport();
    reviewedThen(transport, (call) => transport.coldFill(call, 2000, { reviews: [] }));
    const shownTab = await tab({ transport, persistent: true, locks: fakeLocks() });
    shownTab.client.recordRead(READER, URL, {
      readAt: 500,
      data: {
        title: "Seeded",
        state: "OPEN",
        isDraft: false,
        requestedReviewers: [{ login: "reviewer-user", kind: "user" }],
        reviews: [],
      },
      fields: ["title", "state", "reviewers", "reviews"],
    });
    let release = shownTab.scheduler.want(TARGET, WITH_REVIEWS);
    // While the review re-read's slot is reserved, the surface that wanted reviews goes away.
    const store = shownTab.client.persistentStore!;
    const reserve = store.reserveCall.bind(store);
    let swapped = false;
    vi.spyOn(store, "reserveCall").mockImplementation(async (...args) => {
      if (coldFills(transport) === 0 && transport.calls.length === 1 && !swapped) {
        swapped = true;
        // The row stays shown, now without its reviews.
        const withoutReviews = shownTab.scheduler.want(TARGET, {
          fields: ["title"],
          visibility: "visible",
        });
        release();
        release = withoutReviews;
      }
      return reserve(...args);
    });
    await settle();
    await settle();
    await advance(DUE_STEP_MS);
    expect(swapped).toBe(true);
    const sentWithout = transport.calls.find(({ call }) => !call.revalidate)!.call;
    expect(sentWithout.fields).not.toContain(PullRequestListField.REVIEWERS);

    // Shown with reviews again, they're still owed and read at once: the call that didn't ask
    // for them sets no wait for them.
    shownTab.scheduler.want(TARGET, WITH_REVIEWS);
    release();
    const before = coldFills(transport);
    await advance(2 * DUE_STEP_MS);
    expect(coldFills(transport)).toBe(before + 1);
    const lastColdFill = transport.calls.filter(({ call }) => !call.revalidate).at(-1)!.call;
    expect(lastColdFill.fields).toContain(PullRequestListField.REVIEWERS);
  });

  it("are read again at once when a revalidation shows the pull request updated", async () => {
    const transport = new FakeTransport();
    transport.answer = (call, index) =>
      !call.revalidate
        ? transport.coldFill(call, Date.now())
        : index === 0
          ? revalidation(call, Date.now(), (url) => ({
              etag: 'W/"commented"',
              // Same reviewers requested; someone commented, so GitHub moved its update time.
              fields: {
                ...pullFields(url, "Seeded"),
                requested_reviewers: ["reviewer-user"],
                updated_at: new Date(Date.now() + 1000).toISOString(),
              },
            }))
          : revalidation(call, Date.now(), () => ({ unchanged: true }));
    await shown(transport, undefined, Date.now() - CONFIRM_MS);
    expect(transport.calls[0].call.revalidate).toBe(true);

    await settle();
    await advance(DUE_STEP_MS);

    expect(transport.calls[1]?.call.revalidate).toBe(false);
    expect(transport.calls[1]?.call.fields).toContain(PullRequestListField.REVIEWERS);
  });

  it("are read again at once when a revalidation shows the requested reviewers change", async () => {
    const transport = new FakeTransport();
    transport.answer = (call, index) => {
      if (!call.revalidate) return transport.coldFill(call, 1000 + index);
      if (index === 0)
        return revalidation(call, 1000, (url) => ({
          etag: 'W/"reviewed"',
          // The reviewer reviewed, so GitHub no longer lists them as requested.
          fields: { ...pullFields(url, "Seeded"), requested_reviewers: [] },
        }));
      return revalidation(call, 1000 + index, () => ({ unchanged: true }));
    };
    await shown(transport);
    expect(transport.calls[0].call.revalidate).toBe(true);

    await settle();
    await advance(DUE_STEP_MS);

    expect(transport.calls[1]?.call.revalidate).toBe(false);
    expect(transport.calls[1]?.call.fields).toContain(PullRequestListField.REVIEWERS);
  });

  /** The first revalidation shows the reviewer reviewed; each later one is a 304. */
  function reviewedThen(transport: FakeTransport, coldFill: (call: ListStatsCall) => unknown) {
    transport.answer = (call, index) => {
      if (!call.revalidate) return coldFill(call);
      if (index === 0)
        return revalidation(call, 1000, (url) => ({
          etag: 'W/"reviewed"',
          fields: { ...pullFields(url, "Seeded"), requested_reviewers: [] },
        }));
      return revalidation(call, 1000 + index, () => ({ unchanged: true }));
    };
  }

  const coldFills = (transport: FakeTransport) =>
    transport.calls.filter(({ call }) => !call.revalidate).length;

  const FAILED_RE_READS: [string, (call: ListStatsCall) => unknown][] = [
    [
      "answers deferred",
      (call: ListStatsCall) => ({
        object: "list",
        mode: "cold_fill",
        data: call.prUrls.map((url) => ({ url, status: "deferred" })),
        pull_request_metadata: stamp(2000),
      }),
    ],
    [
      "throws",
      () => {
        throw new Error("the host went away");
      },
    ],
  ];

  it.each(FAILED_RE_READS)(
    "are read again no sooner than 60 s after a re-read that %s",
    async (_name, coldFill) => {
      const transport = new FakeTransport();
      reviewedThen(transport, coldFill);
      await shown(transport);
      await settle();
      await advance(DUE_STEP_MS);
      expect(coldFills(transport)).toBe(1);

      await advance(60_000 - 2 * DUE_STEP_MS);
      expect(coldFills(transport)).toBe(1);

      await advance(2 * DUE_STEP_MS);
      // Still owed: the reviewer change isn't forgotten because a re-read failed.
      expect(coldFills(transport)).toBe(2);
    },
  );

  it.each(FAILED_RE_READS)(
    "are read again no sooner than 60 s after an hourly re-read that %s",
    async (_name, coldFill) => {
      const transport = new FakeTransport();
      transport.answer = (call) =>
        call.revalidate
          ? revalidation(call, Date.now(), () => ({ unchanged: true }))
          : coldFill(call);
      await shown(transport, undefined, Date.now());
      // The backstop's re-read goes on the hour.
      await advance(60 * 60_000 + DUE_STEP_MS);
      expect(coldFills(transport)).toBe(1);

      await advance(60_000 - 2 * DUE_STEP_MS);
      expect(coldFills(transport)).toBe(1);

      await advance(2 * DUE_STEP_MS);
      expect(coldFills(transport)).toBe(2);
    },
  );

  it("aren't read again when GitHub lists the same requested reviewers in another order", async () => {
    const transport = new FakeTransport();
    const updatedAt = new Date(Date.now()).toISOString();
    transport.answer = (call, index) =>
      call.revalidate
        ? revalidation(call, Date.now(), (url) => ({
            etag: `W/"same-${index}"`,
            fields: {
              ...pullFields(url, "Seeded"),
              requested_reviewers: ["reviewer-user"],
              requested_teams: ["example-org/core"],
              updated_at: updatedAt,
            },
          }))
        : transport.coldFill(call, Date.now());
    await shown(
      transport,
      [
        { login: "example-org/core", kind: "team" },
        { login: "reviewer-user", kind: "user" },
      ],
      Date.now() - CONFIRM_MS,
    );
    await advance(2 * CONFIRM_MS);

    expect(transport.calls.length).toBeGreaterThan(1);
    expect(coldFills(transport)).toBe(0);
  });

  it("aren't read on a schedule for a merged pull request", async () => {
    const transport = new FakeTransport();
    const shownTab = await tab({ transport });
    shownTab.client.recordRead(READER, URL, {
      readAt: 500,
      data: { title: "Merged", state: "MERGED", isDraft: false, reviews: [] },
      fields: ["title", "state", "reviews"],
    });
    shownTab.scheduler.want(TARGET, WITH_REVIEWS);
    await settle();
    await advance(30 * 60_000);

    expect(transport.calls).toEqual([]);
  });
});

describe("pacing and priority", () => {
  it("never confirms a merged or closed pull request on its own", async () => {
    const transport = new FakeTransport();
    transport.answer = (call) => transport.coldFill(call, 1000, { state: "MERGED" });
    const { scheduler } = await tab({ transport });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    await advance(2 * 24 * 60 * 60_000);
    expect(transport.calls).toHaveLength(1);

    const closedTransport = new FakeTransport();
    closedTransport.answer = (call, index) =>
      index === 0
        ? closedTransport.coldFill(call, 1000, { state: "CLOSED" })
        : revalidation(call, 2000 + index, () => ({ unchanged: true }));
    const closed = await tab({ transport: closedTransport });
    closed.scheduler.want(TARGET, VISIBLE);
    await settle();
    await advance(2 * 24 * 60 * 60_000);
    expect(closedTransport.calls).toHaveLength(1);
  });

  it("sends visible keys first and at most 25 a call", async () => {
    const transport = new FakeTransport();
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    transport.answer = async (call) => {
      await gate;
      return transport.coldFill(call, 1000);
    };
    const { scheduler } = await tab({ transport });
    for (let number = 1; number <= 30; number += 1)
      scheduler.want({ ...TARGET, url: urlOf(number) }, { fields: ["title"], visibility: "near" });
    scheduler.want({ ...TARGET, url: urlOf(99) }, VISIBLE);
    await settle();

    expect(transport.calls).toHaveLength(1);
    const first = transport.calls[0].call.prUrls;
    expect(first).toHaveLength(25);
    expect(first[0]).toBe(urlOf(99));
    release();
    await settle();
    expect(transport.calls).toHaveLength(2);
    expect(transport.calls[1].call.prUrls).toHaveLength(6);
  });
});

describe("the per-reader cap", () => {
  it("sends at most 6 calls a minute for one reader, and the rest after", async () => {
    const transport = new FakeTransport();
    const { scheduler } = await tab({ transport });
    // 200 pull requests never seen: eight calls of 25.
    for (let number = 1; number <= 200; number += 1)
      scheduler.want(
        { ...TARGET, url: urlOf(number) },
        { fields: ["title"], visibility: "visible" },
      );
    await settle();

    expect(transport.calls).toHaveLength(6);
    // The window frees a minute after the first calls, for at most 6 more.
    await advance(DUE_STEP_MS + 61_000);
    expect(transport.calls.length).toBeGreaterThan(6);
    expect(transport.calls.length).toBeLessThanOrEqual(12);
  });

  it("is shared by two tabs through the leader, and its window survives a handover", async () => {
    const locks = fakeLocks();
    const channel = fakeChannels();
    const leaderActivity = new FakeActivity();
    const leader = await tab({
      persistent: true,
      locks,
      channel,
      activity: leaderActivity,
      tabId: "tab-a",
    });
    const follower = await tab({ persistent: true, locks, channel, tabId: "tab-b" });
    leader.scheduler.want(TARGET, VISIBLE);
    await settle();
    expect(leader.transport.calls).toHaveLength(1);

    // The second tab's keys go through the leader, which counts them in the one window.
    for (let number = 1; number <= 200; number += 1)
      follower.scheduler.prefetch({ ...TARGET, url: urlOf(number) }, ["title"]);
    await settle();
    expect(follower.transport.calls).toHaveLength(0);
    const sent = leader.transport.calls.length;
    expect(sent).toBe(6);

    // The leader hides; the visible tab takes over, and still can't send in this minute.
    leaderActivity.set({ visible: false });
    await settle();
    follower.activity.set({ visible: true });
    await settle();
    void follower.scheduler.refresh([TARGET]);
    await settle();
    expect(follower.transport.calls).toHaveLength(0);
    await advance(DUE_STEP_MS + 61_000);
    expect(follower.transport.calls.length).toBeGreaterThan(0);
    expect(leader.transport.calls).toHaveLength(sent);
  });
});

describe("leadership", () => {
  it("hands over from a hidden leader to a visible tab that asks", async () => {
    const locks = fakeLocks();
    const channel = fakeChannels();
    const leaderActivity = new FakeActivity();
    const leader = await tab({ locks, channel, activity: leaderActivity, tabId: "tab-a" });
    const otherActivity = new FakeActivity();
    otherActivity.state = { visible: false, idleMs: 0 };
    const other = await tab({ locks, channel, activity: otherActivity, tabId: "tab-b" });
    leader.scheduler.want(TARGET, VISIBLE);
    await settle();
    expect(leader.transport.calls).toHaveLength(1);

    leaderActivity.set({ visible: false });
    otherActivity.set({ visible: true });
    await settle();
    other.scheduler.want({ ...TARGET, url: urlOf(8) }, VISIBLE);
    await settle();

    // The new leader sends this tab's key, and the old one's it forwarded on stepping down.
    const sentByOther = other.transport.calls.flatMap((entry) => entry.call.prUrls);
    expect(sentByOther).toContain(urlOf(8));
    expect(sentByOther).toContain(URL);
    expect(leader.transport.calls).toHaveLength(1);
  });

  it("keeps a hidden tab that stepped down from taking the lock back, until no leader is heard", async () => {
    const locks = fakeLocks();
    const channel = fakeChannels();
    const activity = new FakeActivity();
    const stepped = await tab({ locks, channel, activity, tabId: "tab-a" });
    stepped.scheduler.want({ ...TARGET, url: urlOf(1) }, VISIBLE);
    await settle();
    expect(stepped.transport.calls).toHaveLength(1);
    const spy = channel("observer");
    const posted: unknown[] = [];
    spy.onmessage = (event) => posted.push(event.data);

    // Hidden, it hands the lock to a tab that asked, which hasn't taken it yet.
    activity.set({ visible: false });
    spy.postMessage({ type: "want-leader", namespace: NAMESPACE.id, tabId: "tab-b" });
    await settle();
    expect(posted).toContainEqual(
      expect.objectContaining({ type: "stepped-down", tabId: "tab-a" }),
    );
    stepped.scheduler.want({ ...TARGET, url: urlOf(2) }, VISIBLE);
    await settle();

    // The lock is free, but this hidden tab forwards instead of winning it back.
    expect(stepped.transport.calls).toHaveLength(1);
    expect(posted).toContainEqual(expect.objectContaining({ type: "keys", tabId: "tab-a" }));

    // No leader for 30 s, as when the asking tab closed: it leads again and sends.
    await advance(31_000);
    stepped.scheduler.want({ ...TARGET, url: urlOf(3) }, VISIBLE);
    await settle();
    expect(stepped.transport.calls.length).toBeGreaterThan(1);
  });

  it("resends a forwarder's keys when a new leader announces itself", async () => {
    const locks = fakeLocks();
    const channel = fakeChannels();
    const leader = await tab({ locks, channel, tabId: "tab-a" });
    leader.scheduler.want({ ...TARGET, url: urlOf(1) }, VISIBLE);
    await settle();
    const follower = await tab({ locks, channel, tabId: "tab-b" });
    const posted: unknown[] = [];
    const spy = channel("observer");
    spy.onmessage = (event) => posted.push(event.data);
    follower.scheduler.want({ ...TARGET, url: urlOf(2) }, VISIBLE);
    await settle();
    posted.length = 0;

    spy.postMessage({ type: "leader", namespace: NAMESPACE.id, tabId: "tab-c", visible: true });
    await settle();

    expect(posted).toContainEqual(
      expect.objectContaining({
        type: "keys",
        tabId: "tab-b",
        keys: [expect.objectContaining({ url: urlOf(2) })],
      }),
    );
  });
});

describe("hosts that can't name a login", () => {
  function unresolved(call: ListStatsCall): unknown {
    return {
      object: "list",
      mode: call.revalidate ? "revalidate" : "cold_fill",
      data: call.prUrls.map((url) => ({
        url,
        status: "failed",
        login_unresolved: "login_unknown",
      })),
      pull_request_metadata: stamp(1000),
    };
  }

  it("fall back to today's reads after 3 answers in a row name no login", async () => {
    const transport = new FakeTransport();
    transport.answer = unresolved;
    const { scheduler } = await tab({ transport });
    const listener = vi.fn();
    scheduler.subscribeHosts(listener);
    scheduler.want(TARGET, VISIBLE);

    await repeat(3, async (index) => {
      await settle();
      expect(scheduler.hostDisabled(SESSION)).toBe(index === 2);
      await advance(60_000);
    });

    expect(listener).toHaveBeenCalledOnce();
    const calls = transport.calls.length;
    await advance(10 * 60_000);
    expect(transport.calls).toHaveLength(calls);
  });

  it("count strikes only in a row: a named answer resets them", async () => {
    const transport = new FakeTransport();
    transport.answer = (call, index) =>
      index === 2 ? transport.coldFill(call, 1000) : unresolved(call);
    const { scheduler } = await tab({ transport });
    scheduler.want(TARGET, { fields: ["title"], visibility: "visible" });
    await repeat(3, async () => {
      await settle();
      await advance(60_000);
    });
    transport.answer = unresolved;
    void scheduler.refresh([TARGET]);
    await settle();

    expect(scheduler.hostDisabled(SESSION)).toBe(false);
  });

  it("turn the catalog off at once for an answer without the host's stamp", async () => {
    const transport = new FakeTransport();
    transport.answer = () => ({ object: "list", reader: "active-user", data: [] });
    const { scheduler } = await tab({ transport });

    scheduler.want(TARGET, VISIBLE);
    await settle();

    expect(scheduler.hostDisabled(SESSION)).toBe(true);
  });
});

describe("the host's clock", () => {
  it("clears a host's stamps when a new boot answers older than it ever did", async () => {
    const transport = new FakeTransport();
    const { scheduler, client } = await tab({ transport });
    transport.answer = (call) => transport.coldFill(call, 5000, { title: "Before the step" });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    expect(entryOf(client)?.setAt.title?.readAt).toBe(5000);

    // The host restarted with its clock behind: its first answer is older than the last.
    transport.answer = (call) => ({
      ...revalidation(call, 3000, (url) => ({
        etag: 'W/"two"',
        fields: pullFields(url, "After the step"),
      })),
      pull_request_metadata: stamp(3000, "boot-2"),
    });
    await scheduler.refresh([TARGET]);
    await settle();

    expect(entryOf(client)?.data.title).toBe("After the step");
  });
});

describe("an entry loaded from IndexedDB", () => {
  const READER = { sessionId: SESSION, hostId: "host-1", githubHost: GITHUB, login: "active-user" };

  /** An open pull request kept by an earlier page load, read at `readAt` on the host's clock. */
  async function kept(readAt: number, change?: { readAt: number }): Promise<void> {
    const earlier = new PullRequestMetadataClient({
      namespace: NAMESPACE,
      enabled: () => true,
      flushDelayMs: 0,
    });
    await earlier.ready;
    earlier.recordRead(READER, URL, {
      readAt,
      sentAt: Date.now(),
      data: { title: "Kept", state: "OPEN", isDraft: false, updatedAt: Date.now() },
      fields: ["title", "state", "updatedAt"],
    });
    if (change)
      earlier.recordMutationAnswer(READER, URL, { title: "Renamed" }, change.readAt, Date.now());
    await earlier.flush();
    earlier.close();
  }

  /** A tab that keeps the catalog, whose host never answers: only its calls count. */
  async function reloaded() {
    const transport = new FakeTransport();
    transport.answer = () => new Promise(() => {});
    const { scheduler } = await tab({ transport, persistent: true });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    return transport;
  }

  it("waits at most one interval when the host's clock is ahead of the browser's", async () => {
    // The host read it an hour ahead of this browser's clock.
    await kept(Date.now() + 60 * 60_000);
    const transport = await reloaded();
    expect(transport.calls).toEqual([]);

    // Recently updated, so it's confirmed a minute after load, not after the host's hour.
    await advance(CONFIRM_MS + DUE_STEP_MS);
    expect(transport.calls).toHaveLength(1);
    expect(transport.calls[0].call.revalidate).toBe(true);
  });

  it("is due from its last read, not from a later change's answer", async () => {
    // Read 10 s short of an interval ago; a title change answered just now.
    await kept(Date.now() - (CONFIRM_MS - 10_000), { readAt: Date.now() });
    const transport = await reloaded();
    expect(transport.calls).toEqual([]);

    await advance(10_000 + DUE_STEP_MS);
    expect(transport.calls).toHaveLength(1);
  });
});

describe("refresh", () => {
  it("replaces a merged pull request's values, and resolves once answered", async () => {
    const transport = new FakeTransport();
    transport.answer = (call, index) =>
      index === 0
        ? transport.coldFill(call, 1000, { state: "MERGED" })
        : revalidation(call, 2000, (url) => ({
            etag: 'W/"r"',
            fields: { ...pullFields(url, "Reopened"), state: "open" },
          }));
    const { scheduler, client } = await tab({ transport });
    scheduler.want(TARGET, VISIBLE);
    await settle();

    await scheduler.refresh([TARGET]);

    expect(entryOf(client)?.data.state).toBe("OPEN");
  });
});

describe("sessions only another tab has opened", () => {
  it("are sent by the leader with the capabilities the forwarding tab's route lists", async () => {
    const locks = fakeLocks();
    const channel = fakeChannels();
    const leaderTransport = new FakeTransport();
    // The leader never decided this session's route: its own check lists nothing.
    leaderTransport.capabilities.clear();
    const leader = await tab({ locks, channel, transport: leaderTransport, tabId: "tab-a" });
    leader.scheduler.want({ ...TARGET, sessionId: "conv_other", url: urlOf(1) }, VISIBLE);
    await settle();
    const follower = await tab({ locks, channel, tabId: "tab-b" });

    follower.scheduler.want(TARGET, VISIBLE);
    await settle();

    expect(follower.transport.calls).toHaveLength(0);
    expect(leaderTransport.calls.map((entry) => [entry.sessionId, entry.call.prUrls])).toEqual([
      [SESSION, [URL]],
    ]);
  });
});

describe("GitHub's pacing", () => {
  const KEY = githubCooldownKey(GITHUB, "active-user");

  async function seeded(pacers = testPacers()) {
    const transport = new FakeTransport();
    transport.answer = (call, index) =>
      index === 0
        ? transport.coldFill(call, 1000)
        : revalidation(call, 2000 + index, () => ({ unchanged: true }));
    const seededTab = await tab({ transport, pacers: pacers.pacers });
    seededTab.scheduler.want(TARGET, VISIBLE);
    await settle();
    expect(transport.calls).toHaveLength(1);
    return { ...seededTab, ...pacers };
  }

  it("holds automatic reads while the window has been unfocused, and resumes on focus", async () => {
    const { transport, setPaused } = await seeded();
    setPaused(true);

    await advance(CONFIRM_MS + DUE_STEP_MS);
    expect(transport.calls).toHaveLength(1);

    setPaused(false);
    await settle();
    expect(transport.calls).toHaveLength(2);
  });

  it("holds a login's reads through its cooldown, while a refresh still goes", async () => {
    const { transport, scheduler, pacers } = await seeded();
    pacers.cooldowns.rateLimited(KEY, Date.now() + CONFIRM_MS + 5 * 60_000);

    // Due, but held.
    await advance(CONFIRM_MS + DUE_STEP_MS);
    expect(transport.calls).toHaveLength(1);
    await scheduler.refresh([TARGET]);
    expect(transport.calls).toHaveLength(2);

    await advance(CONFIRM_MS + DUE_STEP_MS);
    expect(transport.calls.length).toBeGreaterThan(2);
  });

  it("holds a login's reads while its budget is nearly spent", async () => {
    const { transport, pacers } = await seeded();
    pacers.budgets.observe(KEY, {
      resource: "core",
      limit: 5000,
      remaining: 10,
      resetAt: Date.now() + 30 * 60_000,
    });

    await advance(CONFIRM_MS + DUE_STEP_MS);

    expect(transport.calls).toHaveLength(1);
  });

  it("puts a rate-limited login in a cooldown until GitHub's reset, and keeps its budget", async () => {
    const reset = Math.floor((Date.now() + 20 * 60_000) / 1000);
    const pacers = testPacers();
    const transport = new FakeTransport();
    transport.answer = (call, index) =>
      index === 0
        ? transport.coldFill(call, 1000)
        : {
            object: "list",
            mode: "revalidate",
            data: call.prUrls.map((url) => ({
              url,
              status: "failed",
              login: "active-user",
              rate_limited: true,
            })),
            rate_limit: { core: { remaining: 0, limit: 5000, reset } },
            rate_limited: true,
            pull_request_metadata: stamp(2000),
          };
    const { scheduler } = await tab({ transport, pacers: pacers.pacers });
    scheduler.want(TARGET, VISIBLE);
    await settle();

    await scheduler.refresh([TARGET]);

    expect(pacers.pacers.cooldowns.heldUntil(KEY)).toBe(reset * 1000);
    expect(pacers.pacers.budgets.pace(KEY).pace).toBe("stopped");
    await advance(10 * 60_000);
    expect(transport.calls).toHaveLength(2);
  });
});

describe("rate limits inside an answer", () => {
  const KEY = githubCooldownKey(GITHUB, "active-user");

  async function answeredWith(row: Row, payload: Row = {}) {
    const pacers = testPacers();
    const transport = new FakeTransport();
    transport.answer = (call, index) =>
      index === 0
        ? transport.coldFill(call, 1000)
        : {
            object: "list",
            mode: "revalidate",
            data: call.prUrls.map((url) => ({
              url,
              login: "active-user",
              account: "active",
              ...row,
            })),
            pull_request_metadata: stamp(2000),
            ...payload,
          };
    const { scheduler } = await tab({ transport, pacers: pacers.pacers });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    // A cooldown from before, whose wait has passed: only an answer that wasn't limited ends it.
    pacers.pacers.cooldowns.rateLimited(KEY, Date.now() + 1000);
    await advance(2000);
    await scheduler.refresh([TARGET]);
    return pacers.pacers.cooldowns;
  }

  it("count a found row's rate-limited group, and don't end the cooldown", async () => {
    const cooldowns = await answeredWith({
      status: "found",
      pull: { read_at: 2000, unchanged: true },
      ci: { head_sha: HEAD, reason: "asked", deferred: true, rate_limited: true },
    });

    expect(cooldowns.heldUntil(KEY)).not.toBeNull();
  });

  it("count the answer's own rate_limited for a row it held back", async () => {
    const cooldowns = await answeredWith(
      {
        status: "found",
        pull: { read_at: 2000, unchanged: true },
        ci: { head_sha: HEAD, reason: "asked", deferred: true },
      },
      { rate_limited: true },
    );

    expect(cooldowns.heldUntil(KEY)).not.toBeNull();
  });

  it("end the cooldown for an answer that wasn't limited", async () => {
    const cooldowns = await answeredWith({
      status: "found",
      pull: { read_at: 2000, unchanged: true },
    });

    expect(cooldowns.phase(KEY)).toBeNull();
  });
});

describe("the shared rate window", () => {
  it("falls back to this tab's window when another tab deletes the database", async () => {
    const locks = fakeLocks();
    const leader = await tab({ persistent: true, locks, channel: fakeChannels() });
    leader.scheduler.want(TARGET, VISIBLE);
    await settle();
    expect(leader.client.persisting).toBe(true);

    await new Promise<void>((resolve) => {
      const request = indexedDB.deleteDatabase("omnigent-pr-metadata");
      request.onsuccess = () => resolve();
    });
    for (let number = 1; number <= 200; number += 1)
      leader.scheduler.want(
        { ...TARGET, url: urlOf(number) },
        { fields: ["title"], visibility: "visible" },
      );
    await settle();

    expect(leader.client.persisting).toBe(false);
    // Still capped, now by this tab alone: the call before the delete and 5 more.
    expect(leader.transport.calls).toHaveLength(6);
  });

  it("falls back to this tab's window when a reservation throws", async () => {
    const locks = fakeLocks();
    const leader = await tab({ persistent: true, locks, channel: fakeChannels() });
    const store = leader.client.persistentStore;
    expect(store).not.toBeNull();
    vi.spyOn(store!, "reserveCall").mockRejectedValue(new Error("The transaction was aborted"));

    leader.scheduler.want(TARGET, VISIBLE);
    await settle();

    expect(leader.transport.calls).toHaveLength(1);
  });
});

describe("coalescing", () => {
  it("joins wants within 50 ms at first, and within 250 ms after", async () => {
    const { scheduler, transport } = await tab();
    scheduler.want({ ...TARGET, url: urlOf(1) }, VISIBLE);
    await vi.advanceTimersByTimeAsync(20);
    scheduler.want({ ...TARGET, url: urlOf(2) }, VISIBLE);
    await settle();
    expect(transport.calls.map((entry) => entry.call.prUrls)).toEqual([[urlOf(1), urlOf(2)]]);

    scheduler.want({ ...TARGET, url: urlOf(3) }, VISIBLE);
    await vi.advanceTimersByTimeAsync(200);
    await flush();
    expect(transport.calls).toHaveLength(1);
    scheduler.want({ ...TARGET, url: urlOf(4) }, VISIBLE);
    await settle();
    expect(transport.calls.map((entry) => entry.call.prUrls)[1]).toEqual([urlOf(3), urlOf(4)]);
  });
});

describe("a tab that hears a leader step down", () => {
  it("waits, while hidden, for the tab that asked rather than taking the lock", async () => {
    const locks = fakeLocks();
    const channel = fakeChannels();
    const activity = new FakeActivity();
    activity.state = { visible: false, idleMs: 0 };
    const hidden = await tab({ locks, channel, activity, tabId: "tab-b" });
    const spy = channel("observer");

    spy.postMessage({ type: "stepped-down", namespace: NAMESPACE.id, tabId: "tab-a" });
    await flush();
    hidden.scheduler.want(TARGET, VISIBLE);
    await settle();
    expect(hidden.transport.calls).toHaveLength(0);

    await advance(31_000);
    hidden.scheduler.want({ ...TARGET, url: urlOf(2) }, VISIBLE);
    await settle();
    expect(hidden.transport.calls.length).toBeGreaterThan(0);
  });
});

describe("memory-only catalogs", () => {
  it("run alone: two tabs exchange no messages and take no lock, each counting its own calls", async () => {
    const locks = fakeLocks();
    const tryAcquire = vi.spyOn(locks, "tryAcquire");
    const channel = fakeChannels();
    const observed: unknown[] = [];
    const spy = channel("observer");
    spy.onmessage = (event) => observed.push(event.data);
    const first = await tab({ persistent: false, locks, channel, tabId: "tab-a" });
    const second = await tab({ persistent: false, locks, channel, tabId: "tab-b" });

    first.scheduler.want({ ...TARGET, url: urlOf(1) }, VISIBLE);
    second.scheduler.want({ ...TARGET, sessionId: "conv_2", url: urlOf(2) }, VISIBLE);
    await settle();

    expect(observed).toEqual([]);
    expect(tryAcquire).not.toHaveBeenCalled();
    expect(first.transport.calls.map((entry) => entry.call.prUrls)).toEqual([[urlOf(1)]]);
    expect(second.transport.calls.map((entry) => entry.call.prUrls)).toEqual([[urlOf(2)]]);
  });
});
describe("an hour's GitHub budget", () => {
  const LIST_FIELDS = [
    "title",
    "state",
    "author",
    "reviewers",
    "reviews",
    "labels",
    "ci",
    "size",
    "updatedAt",
    "refs",
  ] as const;
  /** 10 with CI pending all hour, 8 updated 10 minutes ago, 6 hours ago and 6 days ago. */
  const ageOf = (number: number) =>
    number <= 10 ? 5 : number <= 18 ? 10 : number <= 24 ? 3 * 60 : 3 * 24 * 60;

  /** 30 open pull requests shown in one list, with a host whose GitHub never changes. */
  async function anHourOf(idleMs: number) {
    const start = Date.now();
    const transport = new FakeTransport();
    const pulls = (number: number) => ({
      updated_at: new Date(start - ageOf(number) * 60_000).toISOString(),
      ci: number <= 10 ? "pending" : "passing",
    });
    transport.answer = (call) => {
      const number = (url: string) => Number(url.split("/").pop());
      if (!call.revalidate)
        return {
          ...(transport.coldFill(call, Date.now()) as Row),
          data: call.prUrls.map((url) =>
            coldRow(url, Date.now(), {
              ...pulls(number(url)),
              requested_reviewers: [],
              reviews: [],
              labels: [],
            }),
          ),
        };
      return revalidation(
        call,
        Date.now(),
        (url) =>
          call.validators[url]?.pull
            ? { unchanged: true }
            : {
                etag: `W/"pull-${number(url)}"`,
                fields: {
                  ...pullFields(url, `Pull request ${number(url)}`),
                  updated_at: pulls(number(url)).updated_at,
                  labels: [],
                },
              },
        (url) => ({ read_at: Date.now(), state: pulls(number(url)).ci }),
      );
    };
    const activity = new FakeActivity();
    activity.set({ idleMs });
    const { scheduler } = await tab({ transport, activity });
    for (let number = 1; number <= 30; number += 1)
      scheduler.want(
        { ...TARGET, url: urlOf(number) },
        { fields: LIST_FIELDS, visibility: "visible" },
      );
    await settle();
    await advance(60 * 60_000, 1000);
    const revalidations = transport.calls.filter(({ call }) => call.revalidate);
    return {
      calls: transport.calls.length,
      restReads: revalidations.reduce((sum, { call }) => sum + call.prUrls.length, 0),
      // Rows sent without an ETag, which GitHub answers with a 200 its limit counts.
      countedRestReads: revalidations.reduce(
        (sum, { call }) => sum + call.prUrls.filter((url) => !call.validators[url]?.pull).length,
        0,
      ),
      graphqlQueries:
        transport.calls.length -
        revalidations.length +
        revalidations.filter(({ call }) => Object.values(call.validators).some((v) => v.readCi))
          .length,
    };
  }

  it("stays within its budget while someone works in the tab", async () => {
    // Measured: 10 calls, 110 conditional REST reads (30 counted 200s) and 9 GraphQL queries.
    expect(await anHourOf(0)).toEqual({
      calls: 10,
      restReads: 110,
      countedRestReads: 30,
      graphqlQueries: 9,
    });
  }, 60_000);

  it("watches only pending CI while nobody uses it", async () => {
    expect(await anHourOf(IDLE_AFTER_MS)).toEqual({
      calls: 5,
      restReads: 30,
      countedRestReads: 10,
      graphqlQueries: 5,
    });
  }, 60_000);
});

describe("pending CI's backoff", () => {
  const NEW_HEAD = "b".repeat(40);

  /**
   * A shown open pull request with CI pending, cold-filled at the start; `ci` answers each
   * revalidation's CI read by its index. Returns the minutes each revalidation went at.
   */
  async function pendingFor(
    ci: (index: number) => Row | undefined,
    pull: (url: string, index: number) => Row = () => ({ unchanged: true }),
  ) {
    const start = Date.now();
    const minutes: number[] = [];
    const transport = new FakeTransport();
    transport.answer = (call) => {
      if (!call.revalidate) return transport.coldFill(call, Date.now(), { ci: "pending" });
      minutes.push(Math.round((Date.now() - start) / 60_000));
      const answer = ci(minutes.length - 1);
      return revalidation(
        call,
        Date.now(),
        (url) => pull(url, minutes.length - 1),
        answer ? () => answer : undefined,
      );
    };
    const { scheduler } = await tab({ transport });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    await advance(30 * 60_000, 1000);
    return minutes;
  }

  const stillPending = () => ({ read_at: Date.now(), state: "pending" });

  it("doubles after each read that finds CI still pending", async () => {
    expect((await pendingFor(stillPending)).slice(0, 3)).toEqual([3, 9, 21]);
  });

  it.each([
    ["held back", () => ({ deferred: true })],
    ["left out", () => undefined],
  ])("doesn't double after a read whose CI the host %s", async (_name, first) => {
    const minutes = await pendingFor((index) => (index === 0 ? first() : stillPending()));
    // The second read still comes 3 minutes after the first.
    expect(minutes.slice(0, 3)).toEqual([3, 6, 12]);
  });

  it("starts again at 3 minutes once the head moves", async () => {
    const minutes = await pendingFor(
      (index) =>
        index === 1
          ? { head_sha: NEW_HEAD, read_at: Date.now(), state: "pending" }
          : stillPending(),
      (url, index) =>
        index === 1
          ? { etag: 'W/"pushed"', fields: { ...pullFields(url, "Pushed"), head_sha: NEW_HEAD } }
          : { unchanged: true },
    );
    // 3, then 6 later; the push resets it, so the next is 3 later, not 12.
    expect(minutes.slice(0, 3)).toEqual([3, 9, 12]);
  });

  it("starts at 3 minutes when settled CI goes pending again on the same head", async () => {
    const start = Date.now();
    const minutes: number[] = [];
    const transport = new FakeTransport();
    transport.answer = (call) => {
      if (!call.revalidate) return transport.coldFill(call, Date.now(), { ci: "passing" });
      minutes.push(Math.round((Date.now() - start) / 60_000));
      // A rerun: CI asked about from now on is pending, on the head it had.
      return revalidation(
        call,
        Date.now(),
        () => ({ unchanged: true }),
        call.validators[URL]?.readCi ? () => stillPending() : undefined,
      );
    };
    const { scheduler } = await tab({ transport });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    await advance(40 * 60_000, 1000);

    // The 15-minute confirmation finds the rerun pending: then 3, 6 and 12 minutes on, not 6.
    expect(minutes.slice(0, 4)).toEqual([15, 18, 24, 36]);
  });

  it("doesn't count a pending rollup that names the head the pull moved from", async () => {
    const minutes = await pendingFor(
      // GraphQL still answers for the old head after the push.
      () => stillPending(),
      (url, index) =>
        index === 1
          ? { etag: 'W/"pushed"', fields: { ...pullFields(url, "Pushed"), head_sha: NEW_HEAD } }
          : { unchanged: true },
    );
    // The second read moved the head with CI for the old one: the next waits 3 minutes.
    expect(minutes.slice(0, 3)).toEqual([3, 9, 12]);
  });
});

describe("an idle tab, on the document's own activity", () => {
  it("confirms a row it held while idle as soon as the user is back", async () => {
    const transport = new FakeTransport();
    transport.answer = (call) =>
      call.revalidate
        ? revalidation(call, Date.now(), () => ({ unchanged: true }))
        : transport.coldFill(call, Date.now());
    const client = new PullRequestMetadataClient({ namespace: null, enabled: () => true });
    const scheduler = new PullRequestMetadataScheduler({
      client,
      transport,
      enabled: () => true,
      locks: null,
      pacers: testPacers().pacers,
    });
    opened.push(scheduler, client);
    scheduler.want(TARGET, VISIBLE);
    await settle();
    // Nobody uses the tab: settled CI waits, past its 15 minutes.
    await advance(CONFIRM_MS + 60_000);
    expect(transport.calls).toHaveLength(1);

    window.dispatchEvent(new Event("pointerdown"));
    await settle();

    expect(transport.calls.map(({ call }) => call.revalidate)).toEqual([false, true]);
  });

  /** A tab on the document's own activity, showing an open PR with settled CI read at once. */
  async function onDocumentActivity() {
    const transport = new FakeTransport();
    transport.answer = (call) =>
      call.revalidate
        ? revalidation(call, Date.now(), () => ({ unchanged: true }))
        : transport.coldFill(call, Date.now());
    const client = new PullRequestMetadataClient({ namespace: null, enabled: () => true });
    const scheduler = new PullRequestMetadataScheduler({
      client,
      transport,
      enabled: () => true,
      locks: null,
      pacers: testPacers().pacers,
    });
    opened.push(scheduler, client);
    scheduler.want(TARGET, VISIBLE);
    await settle();
    return transport;
  }

  it("is woken by a scroll of the wheel after an idle spell", async () => {
    const transport = await onDocumentActivity();
    await advance(CONFIRM_MS + 60_000);
    expect(transport.calls).toHaveLength(1);

    window.dispatchEvent(new Event("wheel"));
    await settle();

    expect(transport.calls.map(({ call }) => call.revalidate)).toEqual([false, true]);
  });

  it("still confirms its rows hourly while nobody uses it", async () => {
    const transport = await onDocumentActivity();
    await advance(59 * 60_000);
    expect(transport.calls).toHaveLength(1);

    await advance(60_000 + 2 * DUE_STEP_MS);
    expect(transport.calls.map(({ call }) => call.revalidate)).toEqual([false, true]);
  });

  it("sends nothing more for input while someone is using it", async () => {
    const transport = await onDocumentActivity();
    for (const type of ["pointerdown", "keydown", "wheel"]) window.dispatchEvent(new Event(type));
    await settle();
    await advance(60_000);

    expect(transport.calls).toHaveLength(1);
  });
});

describe("the user's hovers, read by the tab they happen in", () => {
  /** A shown open pull request cold-filled at the start; then each answer `answer` gives. */
  async function shownRow(
    options: {
      pacers?: ReturnType<typeof testPacers>;
      answer?: FakeTransport["answer"];
      urls?: string[];
      /** A leading tab, whose reader's minute is kept in IndexedDB. */
      leader?: boolean;
    } = {},
  ) {
    const pacers = options.pacers ?? testPacers();
    const transport = new FakeTransport();
    const later =
      options.answer ??
      ((call: ListStatsCall) => revalidation(call, Date.now(), () => ({ unchanged: true })));
    transport.answer = (call, index) =>
      call.revalidate ? later(call, index) : transport.coldFill(call, Date.now());
    const shown = await tab({
      transport,
      pacers: pacers.pacers,
      ...(options.leader ? { locks: fakeLocks(), channel: fakeChannels() } : {}),
    });
    for (const url of options.urls ?? [URL]) shown.scheduler.want({ ...TARGET, url }, VISIBLE);
    await settle();
    expect(transport.calls.every(({ call }) => !call.revalidate)).toBe(true);
    return { ...shown, ...pacers, coldFills: transport.calls.length };
  }

  const revalidations = (transport: FakeTransport) =>
    transport.calls.filter(({ call }) => call.revalidate);
  /** Let a hover's second of coalescing pass, and what it sends settle. */
  const hoverSettles = () => advance(1000 + DUE_STEP_MS, 500);

  it("reads a hovered row within a second with REST alone, and not again within a minute", async () => {
    const { transport, scheduler } = await shownRow();
    await advance(2 * 60_000);

    scheduler.hover([TARGET]);
    // Hovers within a second go together: nothing before the second is up, then the read.
    await vi.advanceTimersByTimeAsync(999);
    await flush();
    expect(revalidations(transport)).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(1);
    await flush();
    expect(revalidations(transport)).toHaveLength(1);
    // A conditional REST read that asks no CI: no GraphQL.
    expect(revalidations(transport)[0].call.validators[URL]?.readCi).toBe(false);

    scheduler.hover([TARGET]);
    await hoverSettles();
    expect(revalidations(transport)).toHaveLength(1);

    await advance(60_000);
    scheduler.hover([TARGET]);
    await hoverSettles();
    expect(revalidations(transport)).toHaveLength(2);
  });

  it("lets go of a hover whose read failed, and reads the next hover at once", async () => {
    const { transport, scheduler } = await shownRow({
      answer: () => {
        throw new Error("the host went away");
      },
    });
    await advance(2 * 60_000);

    scheduler.hover([TARGET]);
    await hoverSettles();
    expect(revalidations(transport)).toHaveLength(1);
    // Not tried again on its own.
    await advance(30_000);
    expect(revalidations(transport)).toHaveLength(1);

    // The failure recorded nothing, so it doesn't hold the next hover back.
    scheduler.hover([TARGET]);
    await hoverSettles();
    expect(revalidations(transport)).toHaveLength(2);
  });

  it("sends twenty rows hovered within two seconds in at most two calls", async () => {
    const urls = Array.from({ length: 20 }, (_, index) => urlOf(index + 1));
    const { transport, scheduler } = await shownRow({ urls });
    await advance(2 * 60_000);

    await repeat(20, async (index) => {
      scheduler.hover([{ ...TARGET, url: urls[index] }]);
      await vi.advanceTimersByTimeAsync(100);
    });
    await advance(5_000, 500);

    const hovers = revalidations(transport);
    expect(hovers.length).toBeLessThanOrEqual(2);
    expect(hovers.flatMap(({ call }) => call.prUrls).sort()).toEqual([...urls].sort());
  });

  it("sends thirty rows hovered at once as 25 and then the other 5", async () => {
    const urls = Array.from({ length: 30 }, (_, index) => urlOf(index + 1));
    const { transport, scheduler } = await shownRow({ urls });
    await advance(2 * 60_000);

    scheduler.hover(urls.map((url) => ({ ...TARGET, url })));
    await advance(5_000, 500);

    expect(revalidations(transport).map(({ call }) => call.prUrls.length)).toEqual([25, 5]);
  });

  it.each([
    ["is answered", () => ({ unchanged: true })],
    [
      "fails",
      () => {
        throw new Error("the host went away");
      },
    ],
  ])(
    "leaves pending CI's next read where it was when a hover just before it %s",
    async (_name, hoverAnswer) => {
      const start = Date.now();
      const transport = new FakeTransport();
      const reads: { minute: number; readCi: boolean }[] = [];
      transport.answer = (call) => {
        if (!call.revalidate) return transport.coldFill(call, Date.now(), { ci: "pending" });
        const readCi = call.validators[URL]?.readCi === true;
        reads.push({ minute: (Date.now() - start) / 60_000, readCi });
        if (!readCi) {
          const answer = hoverAnswer();
          return revalidation(call, Date.now(), () => answer);
        }
        return revalidation(
          call,
          Date.now(),
          () => ({ unchanged: true }),
          () => ({ read_at: Date.now(), state: "pending" }),
        );
      };
      const { scheduler } = await tab({ transport });
      scheduler.want(TARGET, VISIBLE);
      await settle();

      // Pending CI is next read 3 minutes after the cold fill; hover 10 s before that.
      await advance(3 * 60_000 - 10_000);
      scheduler.hover([TARGET]);
      await advance(10_000 + 2 * DUE_STEP_MS, 500);

      expect(reads.map(({ readCi }) => readCi)).toEqual([false, true]);
      // The schedule's read still comes at 3 minutes, within a due step.
      expect(reads[1].minute).toBeGreaterThanOrEqual(3);
      expect(reads[1].minute).toBeLessThan(3 + (2 * DUE_STEP_MS) / 60_000);
    },
  );

  it("holds a hover through the unfocused pause, and reads it once the pause ends", async () => {
    const { transport, scheduler, setPaused } = await shownRow();
    await advance(2 * 60_000);
    setPaused(true);

    scheduler.hover([TARGET]);
    await hoverSettles();
    expect(revalidations(transport)).toHaveLength(0);

    setPaused(false);
    await hoverSettles();
    expect(revalidations(transport)).toHaveLength(1);
  });

  it("lets go of a hover held for the reader's minute once the tab is hidden", async () => {
    const urls = Array.from({ length: 7 }, (_, index) => urlOf(index + 1));
    const { transport, scheduler, activity } = await shownRow({ urls });
    await advance(2 * 60_000);
    // Six rested rows, one a call, spend the reader's minute.
    await repeat(6, async (index) => {
      scheduler.hover([{ ...TARGET, url: urls[index] }]);
      await hoverSettles();
    });
    expect(revalidations(transport)).toHaveLength(CALLS_PER_READER_PER_MINUTE);
    const readsOfLast = () =>
      revalidations(transport).filter(({ call }) => call.prUrls.includes(urls[6]));

    scheduler.hover([{ ...TARGET, url: urls[6] }]);
    await hoverSettles();
    expect(readsOfLast()).toHaveLength(0);

    // Hidden while it waits: the minute frees, and the hidden tab reads nothing.
    activity.set({ visible: false });
    await advance(2 * 60_000);
    expect(readsOfLast()).toHaveLength(0);
    // Shown again, it isn't read until the user rests on it again.
    activity.set({ visible: true });
    await advance(30_000);
    expect(readsOfLast()).toHaveLength(0);
    scheduler.hover([{ ...TARGET, url: urls[6] }]);
    await hoverSettles();
    expect(readsOfLast()).toHaveLength(1);
  });

  it("sends nothing for a hover where the host serves only cold fills", async () => {
    const { transport, scheduler, coldFills } = await shownRow();
    transport.capabilities = new Set([COLD_FILL_CAPABILITY]);
    await advance(2 * 60_000);

    scheduler.hover([TARGET]);
    await hoverSettles();

    expect(transport.calls).toHaveLength(coldFills);
  });

  it("is answered by a read already out, with no read of its own", async () => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    const { transport, scheduler } = await shownRow({
      answer: async (call) => {
        await held;
        return revalidation(call, Date.now(), () => ({ unchanged: true }));
      },
    });
    // The 15-minute confirmation goes out and waits.
    await advance(CONFIRM_MS + DUE_STEP_MS);
    expect(revalidations(transport)).toHaveLength(1);

    scheduler.hover([TARGET]);
    release();
    await hoverSettles();
    await hoverSettles();

    expect(revalidations(transport)).toHaveLength(1);
  });

  it("sends nothing more once an answer turns the catalog off for the session", async () => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    const urls = [URL, urlOf(2)];
    const { transport, scheduler } = await shownRow({
      urls,
      // A host that rolled back: its answer carries no catalog stamp.
      answer: async () => {
        await held;
        return { object: "list", mode: "revalidate", data: [] };
      },
    });
    await advance(2 * 60_000);
    scheduler.hover([TARGET]);
    await hoverSettles();
    expect(revalidations(transport)).toHaveLength(1);

    // Hovered while that call is out; its answer then turns the catalog off.
    scheduler.hover([{ ...TARGET, url: urlOf(2) }]);
    release();
    await hoverSettles();
    await advance(2 * 60_000);
    scheduler.hover([TARGET]);
    await hoverSettles();

    // The catalog forgot the session's rows, so nothing is left for a hover to read.
    expect(scheduler.hostDisabled(SESSION)).toBe(true);
    expect(revalidations(transport)).toHaveLength(1);
  });

  it("never has two calls out for one reader, a hover's and the schedule's", async () => {
    let active = 0;
    let most = 0;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const urls = [URL, urlOf(2)];
    const { transport, scheduler } = await shownRow({
      urls,
      answer: async (call) => {
        active += 1;
        most = Math.max(most, active);
        await gate;
        active -= 1;
        return revalidation(call, Date.now(), () => ({ unchanged: true }));
      },
    });
    // The reservation for the 15-minute confirmation is slow to answer.
    let reserved!: (allowed: boolean) => void;
    vi.spyOn(
      scheduler as unknown as { reserve: () => Promise<boolean> },
      "reserve",
    ).mockImplementationOnce(
      () =>
        new Promise<boolean>((resolve) => {
          reserved = resolve;
        }),
    );
    await advance(CONFIRM_MS - 30_000 + DUE_STEP_MS);
    await advance(30_000);

    // A hover on the other row while the schedule's slot is being reserved.
    scheduler.hover([{ ...TARGET, url: urlOf(2) }]);
    await hoverSettles();
    expect(revalidations(transport)).toHaveLength(0);

    reserved(true);
    await hoverSettles();
    release();
    await hoverSettles();

    expect(revalidations(transport).length).toBeGreaterThanOrEqual(1);
    expect(most).toBe(1);
  });

  it("leaves CI the schedule still owes owed, though the hover's answer has none", async () => {
    const READER = {
      sessionId: SESSION,
      hostId: "host-1",
      githubHost: GITHUB,
      login: "active-user",
    };
    const transport = new FakeTransport();
    transport.answer = (call, index) =>
      revalidation(
        call,
        Date.now(),
        () => ({ unchanged: true }),
        // The first confirmation's CI read is held back, so CI stays owed.
        index === 0 ? () => ({ reason: "asked", deferred: true }) : undefined,
      );
    const { scheduler, client } = await tab({ transport });
    client.recordRead(READER, URL, {
      readAt: 500,
      data: {
        title: "Seeded",
        state: "OPEN",
        isDraft: false,
        headSha: HEAD,
        baseRef: "main",
        ci: { rollup: "passing", headSha: HEAD, source: "graphql" },
        updatedAt: Date.now(),
      },
      fields: ["title", "state", "refs", "ci", "updatedAt"],
    });
    scheduler.want(TARGET, VISIBLE);
    await settle();
    await advance(2 * 60_000);
    scheduler.hover([TARGET]);
    await hoverSettles();
    await advance(CONFIRM_MS);

    const asks = transport.calls.map(({ call }) => call.validators[URL].readCi);
    // The schedule's read, held back; the hover's, asking none; the schedule's, asking again.
    expect(asks.slice(0, 3)).toEqual([true, false, true]);
  });

  it("starts no scheduled call while a hover's reservation for the reader is out", async () => {
    let active = 0;
    let most = 0;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const urls = [URL, urlOf(2)];
    const { transport, scheduler } = await shownRow({
      urls,
      answer: async (call) => {
        active += 1;
        most = Math.max(most, active);
        await gate;
        active -= 1;
        return revalidation(call, Date.now(), () => ({ unchanged: true }));
      },
    });
    await advance(CONFIRM_MS - 30_000);
    // The hover's reservation is slow to answer, and the 15-minute confirmation falls due.
    let reserved!: (allowed: boolean) => void;
    vi.spyOn(
      scheduler as unknown as { reserve: () => Promise<boolean> },
      "reserve",
    ).mockImplementationOnce(
      () =>
        new Promise<boolean>((resolve) => {
          reserved = resolve;
        }),
    );
    scheduler.hover([{ ...TARGET, url: urlOf(2) }]);
    await advance(30_000 + 2 * DUE_STEP_MS, 500);
    expect(revalidations(transport)).toHaveLength(0);

    reserved(true);
    await advance(DUE_STEP_MS, 500);
    // The hover's call went; the schedule's waits for it.
    expect(revalidations(transport).map(({ call }) => call.prUrls)).toEqual([[urlOf(2)]]);
    release();
    await advance(2 * DUE_STEP_MS, 500);

    expect(revalidations(transport).length).toBeGreaterThanOrEqual(2);
    expect(most).toBe(1);
  });

  it("reads a new head's CI once, when the host reads it for a hover that finds the push", async () => {
    const pushed = "b".repeat(40);
    let ciReads = 0;
    let hovering = false;
    let hovered = false;
    const { transport, scheduler, client } = await shownRow({
      answer: (call) => {
        const readCi = call.validators[URL]?.readCi === true;
        if (readCi) ciReads += 1;
        if (readCi || !hovering || hovered)
          return revalidation(
            call,
            Date.now(),
            () => ({ unchanged: true }),
            readCi
              ? () => ({ head_sha: hovered ? pushed : HEAD, read_at: Date.now(), state: "passing" })
              : undefined,
          );
        // The hover's read finds a push: the host reads the new head's CI on its own.
        hovered = true;
        ciReads += 1;
        return revalidation(
          call,
          Date.now(),
          (url) => ({
            etag: 'W/"pushed"',
            fields: { ...pullFields(url, "Pushed"), head_sha: pushed },
          }),
          () => ({ head_sha: pushed, read_at: Date.now(), state: "passing" }),
        );
      },
    });
    // Confirmed at 15 minutes with CI, at 30 without; at 45, 30 minutes on, CI is due again.
    await advance(44 * 60_000);
    const before = ciReads;

    hovering = true;
    scheduler.hover([TARGET]);
    await hoverSettles();
    await advance(6 * 60_000);

    expect(hovered).toBe(true);
    expect(entryOf(client)?.data.headSha).toBe(pushed);
    // The hover's: its read, with the host's CI, stands for the 45-minute confirmation.
    expect(ciReads - before).toBe(1);
    expect(revalidations(transport)).toHaveLength(3);
  });

  it("doesn't read a pushed head's pending CI again right after a hover's read found it", async () => {
    const pushed = "b".repeat(40);
    const start = Date.now();
    const ciReads: number[] = [];
    let hovering = false;
    let hovered = false;
    const { scheduler, client } = await shownRow({
      answer: (call) => {
        const readCi = call.validators[URL]?.readCi === true;
        const minute = (Date.now() - start) / 60_000;
        if (readCi) ciReads.push(minute);
        if (readCi || !hovering || hovered)
          return revalidation(
            call,
            Date.now(),
            () => ({ unchanged: true }),
            readCi
              ? () => ({ head_sha: hovered ? pushed : HEAD, read_at: Date.now(), state: "passing" })
              : undefined,
          );
        // The hover's read finds a push; the host reads its CI, still pending.
        hovered = true;
        ciReads.push(minute);
        return revalidation(
          call,
          Date.now(),
          (url) => ({
            etag: 'W/"pushed"',
            fields: { ...pullFields(url, "Pushed"), head_sha: pushed },
          }),
          () => ({ head_sha: pushed, read_at: Date.now(), state: "pending" }),
        );
      },
    });
    // Ten minutes after the 15-minute confirmation, which read CI.
    await advance(25 * 60_000);
    const before = ciReads.length;

    hovering = true;
    scheduler.hover([TARGET]);
    await hoverSettles();
    await advance(2 * 60_000);

    expect(entryOf(client)?.data.ci?.rollup).toBe("pending");
    // Only the hover's: pending CI is next read 3 minutes after it, not at once.
    expect(ciReads.length - before).toBe(1);
    await advance(2 * 60_000);
    expect(ciReads.length - before).toBe(2);
  });

  it("reads reviews once when a hover finds the pull request updated", async () => {
    let hovered = false;
    const transport = new FakeTransport();
    transport.answer = (call) => {
      if (!call.revalidate) return transport.coldFill(call, Date.now(), { reviews: [] });
      if (hovered) return revalidation(call, Date.now(), () => ({ unchanged: true }));
      // The hover's read finds a review: GitHub bumped the pull request's updated_at.
      hovered = true;
      return revalidation(call, Date.now(), (url) => ({
        etag: 'W/"reviewed"',
        fields: pullFields(url, "Reviewed"),
      }));
    };
    const { scheduler } = await tab({ transport });
    scheduler.want(TARGET, {
      fields: ["title", "state", "ci", "reviewers", "reviews"],
      visibility: "visible",
    });
    await settle();
    expect(transport.calls).toHaveLength(1);
    await advance(2 * 60_000);

    scheduler.hover([TARGET]);
    await hoverSettles();
    // Past the next confirmation: the reviews are read once, not again.
    await advance(20 * 60_000);

    const coldFills = transport.calls.slice(1).filter(({ call }) => !call.revalidate);
    expect(hovered).toBe(true);
    expect(coldFills).toHaveLength(1);
    expect(coldFills[0].call.fields).toContain(PullRequestListField.REVIEWERS);
  });

  it("adds no GraphQL for a hover that finds nothing changed", async () => {
    const { transport, scheduler, coldFills } = await shownRow();
    // Past the first confirmation, which reads CI, and its minute's cooldown; the next
    // confirmation doesn't fall due in the window.
    await advance(17 * 60_000);
    const before = transport.calls.length;

    scheduler.hover([TARGET]);
    await hoverSettles();
    await advance(5 * 60_000);

    const after = transport.calls.slice(before);
    expect(after).toHaveLength(1);
    // A REST read that asks no CI, answered with no CI, and no cold fill.
    expect(after[0].call.revalidate).toBe(true);
    expect(after[0].call.validators[URL]?.readCi).toBe(false);
    expect(transport.calls.filter(({ call }) => !call.revalidate)).toHaveLength(coldFills);
  });

  it.each([
    ["is answered", () => ({ unchanged: true })],
    [
      "fails",
      () => {
        throw new Error("the host went away");
      },
    ],
  ])(
    "leaves a kept row's first pending-CI read where it was when a hover before it %s",
    async (_name, hoverAnswer) => {
      const READER = {
        sessionId: SESSION,
        hostId: "host-1",
        githubHost: GITHUB,
        login: "active-user",
      };
      const start = Date.now();
      const reads: { minute: number; readCi: boolean }[] = [];
      const transport = new FakeTransport();
      transport.answer = (call) => {
        const readCi = call.validators[URL]?.readCi === true;
        reads.push({ minute: (Date.now() - start) / 60_000, readCi });
        if (!readCi) {
          const answer = hoverAnswer();
          return revalidation(call, Date.now(), () => answer);
        }
        return revalidation(
          call,
          Date.now(),
          () => ({ unchanged: true }),
          () => ({ read_at: Date.now(), state: "pending" }),
        );
      };
      const { scheduler, client } = await tab({ transport });
      // Kept from an earlier visit, read a minute ago with its ETag and CI pending.
      client.recordRead(READER, URL, {
        readAt: start - 60_000,
        data: {
          title: "Kept",
          state: "OPEN",
          isDraft: false,
          author: "author-user",
          requestedReviewers: [],
          labels: [],
          additions: 1,
          deletions: 1,
          changedFiles: 1,
          updatedAt: start - 86_400_000,
          headSha: HEAD,
          baseRef: "main",
          ci: { rollup: "pending", headSha: HEAD, source: "graphql" },
        },
        fields: [...GROUP_FIELDS.pull, "ci"],
        validators: [{ group: "pull", etag: 'W/"kept"', readAt: start - 60_000 }],
      });
      scheduler.want(TARGET, VISIBLE);
      await settle();
      expect(transport.calls).toHaveLength(0);

      // Its first pending-CI read is due 3 minutes after that kept read: 2 minutes from now.
      await advance(2 * 60_000 - 10_000);
      scheduler.hover([TARGET]);
      await advance(10_000 + 2 * DUE_STEP_MS, 500);

      expect(reads.map(({ readCi }) => readCi)).toEqual([false, true]);
      expect(reads[1].minute).toBeGreaterThanOrEqual(2);
      expect(reads[1].minute).toBeLessThan(2 + (2 * DUE_STEP_MS) / 60_000);
    },
  );

  /**
   * Two shown rows: the first cold-filled now, so confirmed at 15 minutes; the second at 10, so
   * not due with it. Returns each row's release and when each revalidation of a row went.
   */
  async function twoRows() {
    const start = Date.now();
    const reads: { url: string; minute: number }[] = [];
    const transport = new FakeTransport();
    transport.answer = (call) => {
      if (!call.revalidate) return transport.coldFill(call, Date.now());
      for (const url of call.prUrls) reads.push({ url, minute: (Date.now() - start) / 60_000 });
      return revalidation(call, Date.now(), () => ({ unchanged: true }));
    };
    const { scheduler } = await tab({ transport });
    const releaseFirst = scheduler.want(TARGET, VISIBLE);
    await settle();
    await advance(10 * 60_000);
    const releaseSecond = scheduler.want({ ...TARGET, url: urlOf(2) }, VISIBLE);
    await settle();
    return { scheduler, reads, releaseFirst, releaseSecond };
  }

  /** Hold the next reservation until the test answers it. */
  function holdNextReservation(scheduler: PullRequestMetadataScheduler) {
    let answer!: (allowed: boolean) => void;
    vi.spyOn(
      scheduler as unknown as { reserve: () => Promise<boolean> },
      "reserve",
    ).mockImplementationOnce(
      () =>
        new Promise<boolean>((resolve) => {
          answer = resolve;
        }),
    );
    return (allowed: boolean) => answer(allowed);
  }

  it("still sends a hover that waited on the schedule's reservation when that one is refused", async () => {
    const { scheduler, reads, releaseFirst } = await twoRows();
    const answerReservation = holdNextReservation(scheduler);
    // The first row's confirmation falls due; its reservation is slow.
    await advance(5 * 60_000 + DUE_STEP_MS, 500);
    scheduler.hover([{ ...TARGET, url: urlOf(2) }]);
    await advance(2000, 500);
    expect(reads).toEqual([]);

    // Refused, and the first row is no longer shown: the schedule has nothing left to send.
    answerReservation(false);
    releaseFirst();
    await advance(2 * DUE_STEP_MS, 500);

    expect(reads.map(({ url }) => url)).toEqual([urlOf(2)]);
  });

  it("still confirms a row that fell due while a hover's reservation was out, when that one is refused", async () => {
    const { scheduler, reads, releaseSecond } = await twoRows();
    await advance(5 * 60_000 - 20_000);
    const answerReservation = holdNextReservation(scheduler);
    scheduler.hover([{ ...TARGET, url: urlOf(2) }]);
    // The hover's reservation is slow; the first row's confirmation falls due meanwhile.
    await advance(20_000 + DUE_STEP_MS, 500);
    expect(reads).toEqual([]);

    // Refused, and the hovered row is no longer shown: the hover has nothing left to send.
    answerReservation(false);
    releaseSecond();
    await advance(2 * DUE_STEP_MS, 500);

    expect(reads.map(({ url }) => url)).toEqual([URL]);
  });

  it("sends no hover whose reservation comes back after the tab was hidden, or one rested on while hidden", async () => {
    const { transport, scheduler, activity } = await shownRow();
    await advance(2 * 60_000);
    const answerReservation = holdNextReservation(scheduler);

    scheduler.hover([TARGET]);
    await vi.advanceTimersByTimeAsync(1000);
    // Hidden and shown again while the reservation is out: the rest ended with the hide.
    activity.set({ visible: false });
    activity.set({ visible: true });
    answerReservation(true);
    await advance(30_000);
    expect(revalidations(transport)).toHaveLength(0);

    activity.set({ visible: false });
    scheduler.hover([TARGET]);
    await hoverSettles();
    activity.set({ visible: true });
    await advance(30_000);
    expect(revalidations(transport)).toHaveLength(0);
  });

  it("sends no hover whose reservation comes back after the tab hid, before it heard so, and spends its slot for the minute", async () => {
    const urls = Array.from({ length: 7 }, (_, index) => urlOf(index + 1));
    const { transport, scheduler, activity } = await shownRow({ urls, leader: true });
    await advance(2 * 60_000);

    scheduler.hover([{ ...TARGET, url: urls[0] }]);
    // The second is up and the slot is being reserved in IndexedDB; then the document hides,
    // and the reservation's answer runs before the tab's visibility listener does.
    await vi.advanceTimersByTimeAsync(1000);
    const reservedAt = Date.now();
    activity.state = { ...activity.state, visible: false };
    await flush();
    expect(revalidations(transport)).toHaveLength(0);
    activity.set({ visible: false });
    activity.set({ visible: true });
    await hoverSettles();
    expect(revalidations(transport)).toHaveLength(0);

    // The unsent hover's slot stays spent: five more rows go in the minute, the sixth waits.
    await repeat(6, async (index) => {
      scheduler.hover([{ ...TARGET, url: urls[index + 1] }]);
      await hoverSettles();
    });
    expect(revalidations(transport)).toHaveLength(CALLS_PER_READER_PER_MINUTE - 1);
    // Until the minute rolls past that reservation.
    await advance(reservedAt + 59_000 - Date.now());
    expect(revalidations(transport)).toHaveLength(CALLS_PER_READER_PER_MINUTE - 1);
    await advance(2 * DUE_STEP_MS);
    expect(revalidations(transport)).toHaveLength(CALLS_PER_READER_PER_MINUTE);
  });

  it("is read by the tab it happens in, never forwarded to the leader", async () => {
    const locks = fakeLocks();
    const channel = fakeChannels();
    const leaderTransport = new FakeTransport();
    leaderTransport.answer = (call) =>
      call.revalidate
        ? revalidation(call, Date.now(), () => ({ unchanged: true }))
        : leaderTransport.coldFill(call, Date.now());
    const leader = await tab({ transport: leaderTransport, locks, channel, tabId: "leader" });
    leader.scheduler.want(TARGET, VISIBLE);
    await settle();
    const forwarderTransport = new FakeTransport();
    forwarderTransport.answer = leaderTransport.answer;
    const forwarder = await tab({ transport: forwarderTransport, locks, channel, tabId: "other" });
    forwarder.scheduler.want(TARGET, VISIBLE);
    await settle();
    const leaderCalls = leaderTransport.calls.length;
    await advance(2 * 60_000);

    forwarder.scheduler.hover([TARGET]);
    await hoverSettles();

    expect(revalidations(forwarderTransport)).toHaveLength(1);
    expect(leaderTransport.calls).toHaveLength(leaderCalls);
  });
});
