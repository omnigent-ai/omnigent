import { describe, expect, it } from "vitest";

import type { GadgetCachedRead } from "../sdk/gadgetProtocol";
import type { GadgetWatchCacheContext } from "./gadgetWatchCache";
import { createGadgetWatchCache } from "./gadgetWatchCache";

const CONTEXT: GadgetWatchCacheContext = {
  origin: "https://omnigent.example.com",
  viewerId: "1001",
  appId: "app-1",
  revisionId: "rev-1",
  capabilities: ["data.read", "data.write"],
  permissions: { writeData: true, publish: false },
  sessionId: "session-1",
};

const read = (
  collection = "cards",
  limit = 100,
  items: unknown[] = [{ id: "c1" }],
): Omit<GadgetCachedRead, "readAt" | "expiresAt"> => ({
  method: "data.v1.list",
  params: { collection, limit },
  result: { items, nextCursor: null },
});

function stored(
  cache: ReturnType<typeof createGadgetWatchCache>,
  entry: Omit<GadgetCachedRead, "readAt" | "expiresAt">,
) {
  cache.store(CONTEXT, entry, cache.begin(CONTEXT));
}

describe("gadget watch cache", () => {
  it("hands a read back only to the context that made it", () => {
    const cache = createGadgetWatchCache();
    stored(cache, read());

    expect(cache.readsFor(CONTEXT)).toEqual([
      { ...read(), readAt: expect.any(String), expiresAt: expect.any(String) },
    ]);
    const others: Partial<GadgetWatchCacheContext>[] = [
      { sessionId: "session-2" },
      { sessionId: null },
      { viewerId: "1002" },
      { revisionId: "rev-2" },
      { appId: "app-2" },
      { origin: "https://other.example.com" },
      { capabilities: ["data.read"] },
      { permissions: { writeData: false, publish: false } },
    ];
    for (const other of others) {
      expect(cache.readsFor({ ...CONTEXT, ...other })).toEqual([]);
    }
  });

  it("keeps reads with different params apart and replaces a read with the same params", () => {
    const cache = createGadgetWatchCache();
    stored(cache, read("cards", 100, [1]));
    stored(cache, read("cards", 50, [2]));
    stored(cache, read("notes", 100, [3]));
    stored(cache, read("cards", 100, [4]));

    expect(cache.readsFor(CONTEXT).map((entry) => entry.result.items)).toEqual([[2], [3], [4]]);
  });

  it("hands over only the most recent reads that fit the budget, and stops at the first that does not", () => {
    const cache = createGadgetWatchCache();
    const page = (name: string, size: number) => read(name, 100, ["x".repeat(size)]);
    stored(cache, page("old", 100));
    stored(cache, page("big", 600));
    stored(cache, page("new", 100));
    const sizeOf = (name: string) =>
      JSON.stringify(cache.readsFor(CONTEXT).find((entry) => entry.params.collection === name))
        .length;
    const budget = sizeOf("new") + sizeOf("old");

    // "big" does not fit after "new", so the older "old" is left out too.
    expect(cache.readsFor(CONTEXT, budget).map((entry) => entry.params.collection)).toEqual([
      "new",
    ]);
    expect(cache.readsFor(CONTEXT, 10)).toEqual([]);
    expect(cache.readsFor(CONTEXT)).toHaveLength(3);
  });

  it("stamps each read with when it was stored and when it expires", () => {
    const cache = createGadgetWatchCache({ ttlMs: 60_000 }, () =>
      Date.parse("2026-01-02T03:04:05.000Z"),
    );
    stored(cache, read());
    expect(cache.readsFor(CONTEXT)[0]).toMatchObject({
      readAt: "2026-01-02T03:04:05.000Z",
      expiresAt: "2026-01-02T03:05:05.000Z",
    });
  });

  it("never keeps an empty page, and a fresh empty page replaces an earlier one", () => {
    const cache = createGadgetWatchCache();
    stored(cache, read("cards", 100, []));
    expect(cache.readsFor(CONTEXT)).toEqual([]);
    stored(cache, read("cards", 100, [{ id: "c1" }]));
    stored(cache, read("cards", 100, []));
    expect(cache.readsFor(CONTEXT)).toEqual([]);
  });

  it("drops reads older than the lifetime", () => {
    let time = 0;
    const cache = createGadgetWatchCache({ ttlMs: 1_000 }, () => time);
    stored(cache, read());
    time = 999;
    expect(cache.readsFor(CONTEXT)).toHaveLength(1);
    time = 1_000;
    expect(cache.readsFor(CONTEXT)).toEqual([]);
    expect(cache.size().entries).toBe(0);
  });

  it("evicts the least recently used read past the per-gadget cap", () => {
    const cache = createGadgetWatchCache({ maxEntriesPerGadget: 2 });
    const other = { ...CONTEXT, sessionId: "session-2" };
    stored(cache, read("a"));
    cache.store(other, read("b"), cache.begin(other));
    // Only the older entry is used, so FIFO would evict it and LRU evicts the other.
    cache.readsFor(CONTEXT);
    cache.store(other, read("c"), cache.begin(other));

    expect(cache.readsFor(CONTEXT).map((entry) => entry.params.collection)).toEqual(["a"]);
    expect(cache.readsFor(other).map((entry) => entry.params.collection)).toEqual(["c"]);
  });

  it("keeps the total under the byte cap, dropping the oldest, and refuses one oversized read", () => {
    const big = (name: string) => read(name, 100, ["x".repeat(400)]);
    const cache = createGadgetWatchCache({ maxBytes: 1_300 });
    stored(cache, big("a"));
    stored(cache, big("b"));
    stored(cache, big("c"));
    expect(cache.size().bytes).toBeLessThanOrEqual(1_300);
    expect(cache.readsFor(CONTEXT).map((entry) => entry.params.collection)).toEqual(["b", "c"]);

    stored(cache, read("huge", 100, ["y".repeat(2_000)]));
    expect(cache.readsFor(CONTEXT).map((entry) => entry.params.collection)).toEqual(["b", "c"]);
  });

  it("forgets one read, or all of a gadget's reads for the viewer in every context", () => {
    const cache = createGadgetWatchCache();
    const elsewhere = { ...CONTEXT, sessionId: "session-2" };
    stored(cache, read("a"));
    stored(cache, read("b"));
    cache.store(elsewhere, read("a"), cache.begin(elsewhere));
    const otherViewer = { ...CONTEXT, viewerId: "1002" };
    cache.store(otherViewer, read("a"), cache.begin(otherViewer));

    cache.drop(CONTEXT, read("a"));
    expect(cache.readsFor(CONTEXT).map((entry) => entry.params.collection)).toEqual(["b"]);

    cache.invalidateGadget(CONTEXT);
    expect(cache.readsFor(CONTEXT)).toEqual([]);
    expect(cache.readsFor(elsewhere)).toEqual([]);
    expect(cache.readsFor(otherViewer)).toHaveLength(1);
  });

  it("ignores a read that started before the gadget was invalidated or the cache cleared", () => {
    const cache = createGadgetWatchCache();
    const beforeWrite = cache.begin(CONTEXT);
    cache.invalidateGadget(CONTEXT);
    cache.store(CONTEXT, read(), beforeWrite);
    expect(cache.readsFor(CONTEXT)).toEqual([]);

    const beforeClear = cache.begin(CONTEXT);
    cache.clear();
    cache.store(CONTEXT, read(), beforeClear);
    expect(cache.size()).toEqual({ entries: 0, bytes: 0 });
  });

  it("with a token forgets only what was stored before that read began", () => {
    const cache = createGadgetWatchCache();
    stored(cache, read("cards", 100, [{ id: "old" }]));
    const began = cache.begin(CONTEXT);
    cache.drop(CONTEXT, read(), began);
    expect(cache.readsFor(CONTEXT)).toEqual([]);

    stored(cache, read("cards", 100, [{ id: "old" }]));
    const beganLater = cache.begin(CONTEXT);
    stored(cache, read("cards", 100, [{ id: "newer" }]));
    cache.drop(CONTEXT, read(), beganLater);
    expect(cache.readsFor(CONTEXT)[0].result.items).toEqual([{ id: "newer" }]);

    cache.drop(CONTEXT, read());
    expect(cache.readsFor(CONTEXT)).toEqual([]);
  });

  it("empties on clear", () => {
    const cache = createGadgetWatchCache();
    stored(cache, read());
    cache.clear();
    expect(cache.readsFor(CONTEXT)).toEqual([]);
    expect(cache.size()).toEqual({ entries: 0, bytes: 0 });
  });
});
