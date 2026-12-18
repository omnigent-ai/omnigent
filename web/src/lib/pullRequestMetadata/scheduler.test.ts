import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PullRequestListField } from "@/gen/omnigent/api/workspace/v1alpha1/workspace_pb";

import { PullRequestMetadataClient } from "./client";
import type { ChannelFactory, LeaderLocks, SchedulerChannel } from "./leadership";
import type { Activity } from "./pacing";
import { PullRequestMetadataScheduler, type ActivitySource, type Target } from "./scheduler";
import type { Namespace } from "./store";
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
function settle(): Promise<void> {
  return repeat(
    30,
    () =>
      new Promise((resolve) => {
        setImmediate(resolve);
      }),
  );
}

/**
 * Move the fake clock in steps, letting IndexedDB and messages run between them: a pass that
 * reserves its slot in IndexedDB finishes before the clock moves on.
 */
function advance(ms: number, step = Math.max(1000, Math.ceil(ms / 120))): Promise<void> {
  return repeat(Math.ceil(ms / step), async (index) => {
    await vi.advanceTimersByTimeAsync(Math.min(step, ms - index * step));
    await settle();
  });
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
  } = {},
) {
  const client = new PullRequestMetadataClient({
    namespace: options.persistent ? NAMESPACE : null,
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

/** A revalidation answer: each row's pull group as `pull`, and the call's read_at. */
function revalidation(call: ListStatsCall, readAt: number, pull: (url: string) => Row): Row {
  return {
    object: "list",
    mode: "revalidate",
    data: call.prUrls.map((url) => ({
      url,
      status: "found",
      login: "active-user",
      account: "active",
      pull: { read_at: readAt, ...pull(url) },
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

    await advance(60_000);

    expect(transport.calls).toHaveLength(2);
    expect(transport.calls[1].call.validators[URL].pull).toBe('W/"one"');
    const entry = entryOf(client);
    expect(entry?.data.title).toBe("From the 200");
    expect(entry?.setAt.title?.readAt).toBe(2000);
    expect(entry?.confirmedAt.pull).toBe(2000);
  });
});

describe("pacing and priority", () => {
  it("never confirms a merged pull request on its own, and a closed one at most daily", async () => {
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
    await advance(23 * 60 * 60_000);
    expect(closedTransport.calls).toHaveLength(1);
    await advance(60 * 60_000);
    expect(closedTransport.calls).toHaveLength(2);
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
    await advance(61_000);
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
    await advance(61_000);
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
    spy.postMessage({ type: "want-leader", namespace: "memory", tabId: "tab-b" });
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

    spy.postMessage({ type: "leader", namespace: "memory", tabId: "tab-c", visible: true });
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
