import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PullRequestMetadataClient } from "./client";
import { PULL_REQUEST_METADATA_DATABASE, PullRequestMetadataStore, type Namespace } from "./store";
import type { CatalogReader } from "./types";

const URL = "https://github.com/example-org/example-repo/pull/7";
const PR = URL;
const ACTIVE: CatalogReader = {
  sessionId: "conv_1",
  hostId: "host-1",
  githubHost: "github.com",
  login: "active-user",
};
const SAVED: CatalogReader = { ...ACTIVE, login: "saved-user" };
const HEAD = "a".repeat(40);
const SCOPE = JSON.stringify(["https://omnigent.example.com", "/api"]);

function namespace(userId: string): Namespace {
  return { id: JSON.stringify(["v1", SCOPE, userId]), scope: SCOPE, userId };
}

const clients: PullRequestMetadataClient[] = [];

/** One tab's catalog; every tab of a test shares the one fake IndexedDB. */
async function tab(
  userId: string | null = "user-1",
  options: Partial<ConstructorParameters<typeof PullRequestMetadataClient>[0]> = {},
): Promise<PullRequestMetadataClient> {
  const client = new PullRequestMetadataClient({
    namespace: userId ? namespace(userId) : null,
    enabled: () => true,
    flushDelayMs: 0,
    ...options,
  });
  clients.push(client);
  await client.ready;
  return client;
}

function title(
  client: PullRequestMetadataClient,
  reader: CatalogReader = ACTIVE,
): string | undefined {
  return client.get({ pr: PR, reader })?.data.title;
}

/** Rewrite the one stored entry, as another script on the origin could. */
async function editStored(edit: (entry: { data: Record<string, unknown> }) => void): Promise<void> {
  const database = await new Promise<IDBDatabase>((resolve) => {
    const request = indexedDB.open(PULL_REQUEST_METADATA_DATABASE, 1);
    request.onsuccess = () => resolve(request.result);
  });
  const transaction = database.transaction("entries", "readwrite");
  const store = transaction.objectStore("entries");
  const all = await new Promise<{ entry: { data: Record<string, unknown> } }[]>((resolve) => {
    const request = store.getAll();
    request.onsuccess = () => resolve(request.result);
  });
  edit(all[0].entry);
  store.put(all[0]);
  await new Promise((resolve) => {
    transaction.oncomplete = resolve;
  });
  database.close();
}

async function databaseNames(): Promise<string[]> {
  return (await indexedDB.databases()).map((database) => database.name ?? "");
}

beforeEach(() => {
  globalThis.indexedDB = new IDBFactory();
});

afterEach(() => {
  for (const client of clients.splice(0)) client.close();
  vi.useRealTimers();
});

describe("persistence", () => {
  it("keeps an entry for the next load in the same namespace", async () => {
    const first = await tab();
    first.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Kept" }, fields: ["title"] });
    await first.flush();
    first.close();

    const next = await tab();

    expect(title(next)).toBe("Kept");
  });

  it("keeps a cold fill's review decision for the next load, beside the reviews", async () => {
    const first = await tab();
    first.recordRead(ACTIVE, URL, {
      readAt: 10,
      data: { reviews: [{ login: "approver-user", state: "APPROVED" }] },
      fields: ["reviews"],
      reviewDecision: { decision: "REVIEW_REQUIRED", headSha: HEAD },
    });
    await first.flush();
    first.close();

    const next = await tab();

    expect(next.get({ pr: PR, reader: ACTIVE })?.reviewDecision).toEqual({
      decision: "REVIEW_REQUIRED",
      headSha: HEAD,
    });
  });

  it("drops only a malformed review decision, keeping the rest of the entry", async () => {
    const first = await tab();
    first.recordRead(ACTIVE, URL, {
      readAt: 10,
      data: { title: "Kept", reviews: [{ login: "approver-user", state: "APPROVED" }] },
      fields: ["title", "reviews"],
      reviewDecision: { decision: "APPROVED", headSha: HEAD },
    });
    await first.flush();
    first.close();
    // A shape a later version might write.
    await editStored((entry) => {
      (entry as { reviewDecision?: unknown }).reviewDecision = { decision: "MAYBE", head: HEAD };
    });

    const next = await tab();

    expect(title(next)).toBe("Kept");
    expect(next.get({ pr: PR, reader: ACTIVE })?.reviewDecision).toBeUndefined();
  });

  it("hides another namespace's entries, and deletes another viewer's on this server", async () => {
    const first = await tab("user-1");
    first.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "User one's" }, fields: ["title"] });
    await first.flush();
    first.close();

    const other = await tab("user-2");
    expect(title(other)).toBeUndefined();
    other.close();

    // The other viewer's load deleted user 1's namespace: a sign-out that ran no app code.
    expect(title(await tab("user-1"))).toBeUndefined();
  });

  it("keeps memory only when no namespace can be named, opening nothing", async () => {
    const open = vi.spyOn(indexedDB, "open");
    const client = await tab(null);

    client.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Memory" }, fields: ["title"] });
    await client.flush();

    expect(title(client)).toBe("Memory");
    expect(client.persisting).toBe(false);
    expect(open).not.toHaveBeenCalled();
  });

  it("drops a stored record whose URL isn't the pull request its key names", async () => {
    const first = await tab();
    first.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Moved" }, fields: ["title"] });
    await first.flush();
    first.close();
    await editStored((entry) => {
      entry.data.url = "https://github.com/example-org/example-repo/pull/8";
      entry.data.number = 8;
    });

    expect(title(await tab())).toBeUndefined();
  });

  it("drops a stored record that fails validation instead of showing it", async () => {
    const first = await tab();
    first.recordRead(ACTIVE, URL, {
      readAt: 10,
      data: { title: "Tampered" },
      fields: ["title"],
    });
    await first.flush();
    first.close();
    const database = await new Promise<IDBDatabase>((resolve) => {
      const request = indexedDB.open(PULL_REQUEST_METADATA_DATABASE, 1);
      request.onsuccess = () => resolve(request.result);
    });
    const transaction = database.transaction("entries", "readwrite");
    const store = transaction.objectStore("entries");
    const all = await new Promise<{ entry: { validators: unknown } }[]>((resolve) => {
      const request = store.getAll();
      request.onsuccess = () => resolve(request.result);
    });
    // An ETag that could inject a header if it ever reached one.
    all[0].entry.validators = { pull: { group: "pull", etag: 'W/"a"\r\nX: y', readAt: 10 } };
    store.put(all[0]);
    await new Promise((resolve) => {
      transaction.oncomplete = resolve;
    });
    database.close();

    expect(title(await tab())).toBeUndefined();
  });
});

describe("readers", () => {
  it("forgets the old login's entries when another login answers newer for the repository", async () => {
    const client = await tab();
    client.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "As active" }, fields: ["title"] });

    client.recordRead(SAVED, URL, { readAt: 20, data: { title: "As saved" }, fields: ["title"] });

    expect(title(client, ACTIVE)).toBeUndefined();
    expect(title(client, SAVED)).toBe("As saved");
    // A late answer stamped before the switch changes nothing.
    client.recordRead(ACTIVE, URL, { readAt: 15, data: { title: "Late" }, fields: ["title"] });
    expect(title(client, ACTIVE)).toBeUndefined();
    expect(title(client, SAVED)).toBe("As saved");
    // It wasn't recorded at all: forgetting the new reader doesn't bring it back.
    const forgotten = await tab(null);
    forgotten.recordRead(SAVED, URL, {
      readAt: 20,
      data: { title: "As saved" },
      fields: ["title"],
    });
    forgotten.recordRead(ACTIVE, URL, { readAt: 15, data: { title: "Late" }, fields: ["title"] });
    forgotten.forget(SAVED);
    expect(title(forgotten, ACTIVE)).toBeUndefined();
    await client.flush();
    client.close();

    const next = await tab();
    expect(title(next, ACTIVE)).toBeUndefined();
    expect(title(next, SAVED)).toBe("As saved");
  });

  it("forgets a session's readers on its old host when it moves to another host", async () => {
    const client = await tab();
    client.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Old host" }, fields: ["title"] });
    const other = "https://github.com/example-org/other-repo/pull/8";
    client.recordRead(ACTIVE, other, {
      readAt: 10,
      data: { title: "Old host" },
      fields: ["title"],
    });
    const moved = { ...ACTIVE, hostId: "host-2" };

    client.recordRead(moved, URL, {
      sentAt: 200,
      readAt: 20,
      data: { title: "New host" },
      fields: ["title"],
    });

    expect(title(client, ACTIVE)).toBeUndefined();
    expect(client.get({ pr: other, reader: ACTIVE })).toBeUndefined();
    expect(title(client, moved)).toBe("New host");
  });

  it("takes a new host's answer even when its clock is behind the old host's", async () => {
    const client = await tab();
    client.recordRead(ACTIVE, URL, {
      readAt: 1_000_000,
      data: { title: "Old host" },
      fields: ["title"],
    });
    const moved = { ...ACTIVE, hostId: "host-2" };

    client.recordRead(moved, URL, {
      sentAt: 200,
      readAt: 10,
      data: { title: "New host" },
      fields: ["title"],
    });

    expect(title(client, moved)).toBe("New host");
    expect(title(client, ACTIVE)).toBeUndefined();
  });

  it("refuses a late answer from the host a session moved away from", async () => {
    const client = await tab(null);
    client.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Old host" }, fields: ["title"] });
    const moved = { ...ACTIVE, hostId: "host-2" };
    client.recordRead(moved, URL, {
      sentAt: 200,
      readAt: 5,
      data: { title: "New host" },
      fields: ["title"],
    });

    // A call sent to the old host before the move answers after it, with any clock.
    client.recordRead(ACTIVE, URL, {
      sentAt: 150,
      readAt: 1_000_000,
      data: { title: "Late" },
      fields: ["title"],
    });
    const other = "https://github.com/example-org/other-repo/pull/8";
    client.recordRead(ACTIVE, other, {
      sentAt: 150,
      readAt: 1_000_000,
      data: { title: "Late" },
      fields: ["title"],
    });

    expect(title(client, moved)).toBe("New host");
    expect(title(client, ACTIVE)).toBeUndefined();
    expect(client.get({ pr: other, reader: ACTIVE })).toBeUndefined();
  });

  it("lets a session move back to a host it left, for a call sent after the move", async () => {
    const client = await tab(null);
    const moved = { ...ACTIVE, hostId: "host-2" };
    client.recordRead(ACTIVE, URL, {
      sentAt: 100,
      readAt: 10,
      data: { title: "Host one" },
      fields: ["title"],
    });
    client.recordRead(moved, URL, {
      sentAt: 200,
      readAt: 10,
      data: { title: "Host two" },
      fields: ["title"],
    });

    client.recordRead(ACTIVE, URL, {
      sentAt: 300,
      readAt: 5,
      data: { title: "Back" },
      fields: ["title"],
    });

    expect(title(client, ACTIVE)).toBe("Back");
    expect(title(client, moved)).toBeUndefined();
  });

  it("keeps a session's move across a reload, refusing the old host's late answer", async () => {
    const first = await tab();
    const moved = { ...ACTIVE, hostId: "host-2" };
    first.recordRead(ACTIVE, URL, {
      sentAt: 100,
      readAt: 10,
      data: { title: "Host one" },
      fields: ["title"],
    });
    first.recordRead(moved, URL, {
      sentAt: 200,
      readAt: 10,
      data: { title: "Host two" },
      fields: ["title"],
    });
    await first.flush();
    first.close();

    const next = await tab();
    next.recordRead(ACTIVE, URL, {
      sentAt: 150,
      readAt: 1_000_000,
      data: { title: "Late" },
      fields: ["title"],
    });

    expect(title(next, moved)).toBe("Host two");
    expect(title(next, ACTIVE)).toBeUndefined();
  });

  it("shares a session's move with another open tab, which then refuses the old host", async () => {
    const mover = await tab();
    const other = await tab();
    other.recordRead(ACTIVE, URL, {
      sentAt: 100,
      readAt: 10,
      data: { title: "Host one" },
      fields: ["title"],
    });
    await other.flush();
    const moved = { ...ACTIVE, hostId: "host-2" };

    mover.recordRead(moved, URL, {
      sentAt: 200,
      readAt: 10,
      data: { title: "Host two" },
      fields: ["title"],
    });
    await mover.flush();
    await vi.waitFor(() => expect(title(other, moved)).toBe("Host two"));
    other.recordRead(ACTIVE, URL, {
      sentAt: 150,
      readAt: 1_000_000,
      data: { title: "Late" },
      fields: ["title"],
    });

    expect(title(other, ACTIVE)).toBeUndefined();
    expect(title(other, moved)).toBe("Host two");
  });

  it("keeps a move back across a reload, refusing the host it left again", async () => {
    const first = await tab();
    const moved = { ...ACTIVE, hostId: "host-2" };
    const read = (shown: string, sentAt: number, readAt = 10) => ({
      sentAt,
      readAt,
      data: { title: shown },
      fields: ["title" as const],
    });
    first.recordRead(ACTIVE, URL, read("Host one", 100));
    first.recordRead(moved, URL, read("Host two", 200));
    await first.flush();
    first.close();

    // After a reload, a call sent to host one after the move takes the session back.
    const second = await tab();
    second.recordRead(ACTIVE, URL, read("Back", 300, 5));
    expect(title(second, ACTIVE)).toBe("Back");
    await second.flush();
    second.close();

    const third = await tab();
    third.recordRead(moved, URL, read("Late", 250, 1_000_000));
    expect(title(third, ACTIVE)).toBe("Back");
    expect(title(third, moved)).toBeUndefined();
  });

  it("shares a move back with another open tab, which then refuses the host it left", async () => {
    const mover = await tab();
    const other = await tab();
    const moved = { ...ACTIVE, hostId: "host-2" };
    const read = (shown: string, sentAt: number, readAt = 10) => ({
      sentAt,
      readAt,
      data: { title: shown },
      fields: ["title" as const],
    });
    mover.recordRead(ACTIVE, URL, read("Host one", 100));
    mover.recordRead(moved, URL, read("Host two", 200));
    await mover.flush();
    await vi.waitFor(() => expect(title(other, moved)).toBe("Host two"));

    mover.recordRead(ACTIVE, URL, read("Back", 300, 5));
    await mover.flush();
    await vi.waitFor(() => expect(title(other, ACTIVE)).toBe("Back"));
    other.recordRead(moved, URL, read("Late", 250, 1_000_000));

    expect(title(other, moved)).toBeUndefined();
    expect(title(other, ACTIVE)).toBe("Back");
  });

  it("refuses a change's answer recorded without its send time once the session moved", async () => {
    const client = await tab(null);
    const moved = { ...ACTIVE, hostId: "host-2" };
    client.recordRead(ACTIVE, URL, {
      sentAt: 100,
      readAt: 10,
      data: { title: "Host one" },
      fields: ["title"],
    });
    client.recordRead(moved, URL, {
      sentAt: 200,
      readAt: 10,
      data: { title: "Host two" },
      fields: ["title"],
    });

    client.recordMutationAnswer(ACTIVE, URL, { isDraft: true }, 1_000_000);
    client.recordMutationAnswer(moved, URL, { isDraft: true }, 20);

    expect(client.get({ pr: PR, reader: ACTIVE })).toBeUndefined();
    expect(client.get({ pr: PR, reader: moved })?.data).toMatchObject({
      title: "Host two",
      isDraft: true,
    });

    // With its send time, a change answered by the host the session left takes it back.
    client.recordMutationAnswer(ACTIVE, URL, { isDraft: false }, 5, 300);
    expect(client.get({ pr: PR, reader: ACTIVE })?.data.isDraft).toBe(false);
    expect(client.get({ pr: PR, reader: moved })).toBeUndefined();
  });

  it("refuses an answer about a pull request on another GitHub host than the reader's", async () => {
    const client = await tab(null);
    const enterprise = { ...ACTIVE, githubHost: "code.example.com" };

    client.recordRead(enterprise, URL, {
      readAt: 10,
      data: { title: "Elsewhere" },
      fields: ["title"],
    });

    expect(client.get({ pr: PR, reader: enterprise })).toBeUndefined();
    expect(client.get({ pr: PR, reader: ACTIVE })).toBeUndefined();
  });

  it("forgets a reader, or a whole session, in memory and on the device", async () => {
    const client = await tab();
    client.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Forgotten" }, fields: ["title"] });
    await client.flush();

    client.forget({ sessionId: "conv_1" });
    await client.flush();

    expect(title(client)).toBeUndefined();
    client.close();
    expect(title(await tab())).toBeUndefined();
  });
});

describe("mutations", () => {
  it("hold their fields until a read with a later read_at", async () => {
    const client = await tab();
    client.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Before" }, fields: ["title"] });

    client.recordMutationAnswer(ACTIVE, URL, { title: "Renamed" }, 30);
    client.recordRead(ACTIVE, URL, { readAt: 20, data: { title: "Before" }, fields: ["title"] });

    expect(title(client)).toBe("Renamed");
    client.recordRead(ACTIVE, URL, {
      readAt: 40,
      data: { title: "Renamed on GitHub" },
      fields: ["title"],
    });
    expect(title(client)).toBe("Renamed on GitHub");
  });

  it("show an optimistic value in memory only, until it settles or rolls back", async () => {
    const client = await tab();
    client.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Before" }, fields: ["title"] });
    const listener = vi.fn();
    client.subscribe({ pr: PR, reader: ACTIVE }, listener);

    const pending = client.applyOptimistic(ACTIVE, URL, { title: "Expected" });
    expect(title(client)).toBe("Expected");
    expect(listener).toHaveBeenCalled();
    await client.flush();
    client.close();
    // Another tab sees only the answer, never the overlay.
    const other = await tab();
    expect(title(other)).toBe("Before");

    pending.rollBack();
  });

  it("drop an optimistic value that outlives its mutation by a minute", async () => {
    vi.useFakeTimers();
    const client = await tab(null);
    client.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Before" }, fields: ["title"] });
    client.applyOptimistic(ACTIVE, URL, { title: "Expected" });

    vi.advanceTimersByTime(60_000);

    expect(title(client)).toBe("Before");
  });
});

describe("tabs", () => {
  it("merge their writes in one transaction, newest field first, and tell each other", async () => {
    const first = await tab();
    const second = await tab();
    first.recordRead(ACTIVE, URL, { readAt: 30, data: { title: "Newest" }, fields: ["title"] });
    second.recordRead(ACTIVE, URL, { readAt: 20, data: { title: "Older" }, fields: ["title"] });
    second.recordRead(ACTIVE, URL, {
      readAt: 20,
      data: { author: "author-user" },
      fields: ["author"],
    });

    await first.flush();
    await second.flush();

    // The second tab's flush merged with the stored entry rather than overwrite it.
    expect(title(second)).toBe("Newest");
    expect(second.get({ pr: PR, reader: ACTIVE })?.data.author).toBe("author-user");
    await vi.waitFor(() =>
      expect(first.get({ pr: PR, reader: ACTIVE })?.data.author).toBe("author-user"),
    );
    first.close();
    second.close();
    const third = await tab();
    expect(title(third)).toBe("Newest");
    expect(third.get({ pr: PR, reader: ACTIVE })?.data.author).toBe("author-user");
  });

  it("can't write a namespace another tab revoked, and drop what they hold", async () => {
    const stale = await tab();
    const signedOut = await tab();
    stale.recordRead(ACTIVE, URL, {
      readAt: 10,
      data: { title: "Before sign-out" },
      fields: ["title"],
    });

    await signedOut.revoke();
    await stale.flush();

    expect(title(stale)).toBeUndefined();
    expect(stale.persisting).toBe(false);
    expect(title(await tab())).toBeUndefined();
  });
});

describe("the flag", () => {
  it("writes nothing once it reads off at a flush, and asks for the cleanup", async () => {
    let enabled = true;
    const onDisabled = vi.fn();
    const client = await tab("user-1", { enabled: () => enabled, onDisabled });
    client.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Not kept" }, fields: ["title"] });

    enabled = false;
    await client.flush();

    expect(onDisabled).toHaveBeenCalledOnce();
    expect(client.persisting).toBe(false);
    expect(title(await tab())).toBeUndefined();
  });

  it("deletes the database while another tab holds it open, which closes that tab's copy", async () => {
    const open = await tab();
    open.recordRead(ACTIVE, URL, { readAt: 10, data: { title: "Held open" }, fields: ["title"] });
    await open.flush();
    expect(await databaseNames()).toContain(PULL_REQUEST_METADATA_DATABASE);

    await new Promise<void>((resolve) => {
      const request = indexedDB.deleteDatabase(PULL_REQUEST_METADATA_DATABASE);
      request.onsuccess = () => resolve();
    });

    expect(await databaseNames()).not.toContain(PULL_REQUEST_METADATA_DATABASE);
    expect(open.persisting).toBe(false);
    // That tab keeps memory only, and writes nothing that would re-create the database.
    open.recordRead(ACTIVE, URL, { readAt: 20, data: { title: "Memory" }, fields: ["title"] });
    await open.flush();
    expect(await databaseNames()).not.toContain(PULL_REQUEST_METADATA_DATABASE);
  });
});

describe("memory", () => {
  it("keeps an entry with a pending write until its flush, however full memory is", async () => {
    const client = await tab("user-1", { maxMemoryEntries: 1, flushDelayMs: 60_000 });
    const url = (number: number) => `https://github.com/example-org/example-repo/pull/${number}`;
    client.recordRead(ACTIVE, url(1), { readAt: 10, data: { title: "First" }, fields: ["title"] });
    client.recordRead(ACTIVE, url(2), { readAt: 10, data: { title: "Second" }, fields: ["title"] });

    expect(client.get({ pr: url(1), reader: ACTIVE })?.data.title).toBe("First");
    await client.flush();
    client.close();
    const next = await tab();
    expect(next.get({ pr: url(1), reader: ACTIVE })?.data.title).toBe("First");
    expect(next.get({ pr: url(2), reader: ACTIVE })?.data.title).toBe("Second");
  });

  it("evicts the least recently used entry nobody subscribes to", async () => {
    const client = await tab(null, { maxMemoryEntries: 2 });
    const url = (number: number) => `https://github.com/example-org/example-repo/pull/${number}`;
    client.recordRead(ACTIVE, url(1), {
      readAt: 10,
      data: { title: "Watched" },
      fields: ["title"],
    });
    client.subscribe({ pr: url(1), reader: ACTIVE }, () => {});
    client.recordRead(ACTIVE, url(2), { readAt: 10, data: { title: "Idle" }, fields: ["title"] });

    client.recordRead(ACTIVE, url(3), { readAt: 10, data: { title: "New" }, fields: ["title"] });

    expect(client.get({ pr: url(1), reader: ACTIVE })?.data.title).toBe("Watched");
    expect(client.get({ pr: url(2), reader: ACTIVE })).toBeUndefined();
    expect(client.get({ pr: url(3), reader: ACTIVE })?.data.title).toBe("New");
  });
});

describe("the store", () => {
  it("closes its own connection when another tab deletes the database", async () => {
    const store = await PullRequestMetadataStore.open(namespace("user-1"), () => {});
    await store.load();

    await new Promise<void>((resolve) => {
      const request = indexedDB.deleteDatabase(PULL_REQUEST_METADATA_DATABASE);
      request.onsuccess = () => resolve();
    });

    expect(store.isClosed).toBe(true);
    expect(await databaseNames()).not.toContain(PULL_REQUEST_METADATA_DATABASE);
  });
});
