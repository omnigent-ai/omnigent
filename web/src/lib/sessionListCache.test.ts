import { afterEach, describe, it, expect, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import type { Conversation, ConversationsPage } from "@/hooks/useConversations";
import { setOmnigentHostConfig } from "@/lib/host";
import type { Session } from "@/lib/types";
import {
  type ConversationsInfiniteData,
  type SessionListWireItem,
  clearRecentlyCreated,
  collectConversationIds,
  conversationRowFromSession,
  filtersFromConversationQueryKey,
  insertCreatedRowIntoCaches,
  parseProjectSessionsQueryKey,
  insertNewRowsIntoPages,
  isMarkedNew,
  markRecentlyCreated,
  mergeItemsIntoPages,
  nullsToUndefined,
  overlayArchivedIntoCaches,
  settleUpdatedAtIntoCaches,
  overlayTitleIntoCaches,
  recentlyCreatedSessions,
  removeIdsFromPages,
  settleOpenSessionRow,
  unmarkRecentlyCreated,
} from "./sessionListCache";

function conv(id: string, overrides: Partial<Conversation> = {}): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    status: "idle",
    ...overrides,
  };
}

function data(...pages: Conversation[][]): ConversationsInfiniteData {
  return {
    pages: pages.map((rows): ConversationsPage => ({
      data: rows,
      first_id: rows[0]?.id ?? null,
      last_id: rows[rows.length - 1]?.id ?? null,
      has_more: false,
    })),
    pageParams: pages.map(() => undefined),
  };
}

const DEFAULT_FILTERS = { searchQuery: "", includeArchived: false };

describe("mergeItemsIntoPages", () => {
  it("overlays changed fields onto the matching row", () => {
    const before = data([conv("a", { status: "idle", title: "old" }), conv("b")]);
    const items = new Map<string, SessionListWireItem>([
      ["a", { id: "a", status: "running", title: "new" }],
    ]);

    const { data: after, found } = mergeItemsIntoPages(before, items, DEFAULT_FILTERS);

    // The matched row reflects the wire values; the proof the delta
    // traversed into the cache (a broken merge would leave "old"/"idle").
    expect(after!.pages[0].data[0]).toMatchObject({
      id: "a",
      status: "running",
      title: "new",
    });
    // Untouched row keeps its identity (no needless re-render churn).
    expect(after!.pages[0].data[1]).toBe(before.pages[0].data[1]);
    // `found` reports the id so the caller doesn't treat it as a new session.
    expect(found).toEqual(new Set(["a"]));
  });

  it("clears a previously-set field when the wire carries the cleared key", () => {
    const before = data([conv("a", { runner_id: "rnr_old" })]);
    // Frames arrive already run through nullsToUndefined, so a cleared field
    // is present with an `undefined` value (not absent) — that's what lets the
    // merge detect and apply the clear. The key being present is the point: a
    // key-absent overlay would leave the stale "rnr_old".
    const items = new Map<string, SessionListWireItem>([["a", { id: "a", runner_id: undefined }]]);

    const { data: after, found } = mergeItemsIntoPages(before, items, DEFAULT_FILTERS);

    // runner_id went non-null → cleared: the cached value must be replaced,
    // landing as undefined (the list's absent-field shape), not the stale value.
    expect(after).not.toBe(before);
    expect(after!.pages[0].data[0].runner_id).toBeUndefined();
    expect(found).toEqual(new Set(["a"]));
  });

  it("leaves a cached search_snippet intact when the wire omits the key", () => {
    // search_snippet is search-only: the WS stream excludes it from its dump,
    // so a changed/snapshot frame never carries the key. A key-absent overlay
    // must NOT touch the snippet the search response put in the cache — this is
    // what stops the palette's match preview from flickering away on a tick.
    const before = data([conv("a", { search_snippet: "…setup.py test…" })]);
    const items = new Map<string, SessionListWireItem>([["a", { id: "a", status: "running" }]]);

    const { data: after } = mergeItemsIntoPages(before, items, DEFAULT_FILTERS);

    // Snippet survives; only the field the frame carried is applied.
    expect(after!.pages[0].data[0].search_snippet).toBe("…setup.py test…");
    expect(after!.pages[0].data[0].status).toBe("running");
  });

  it("returns the same data reference when nothing actually changed", () => {
    const before = data([conv("a", { status: "running" })]);
    // Wire item restates the current values — an idempotent snapshot replay.
    const items = new Map<string, SessionListWireItem>([["a", { id: "a", status: "running" }]]);

    const { data: after, found } = mergeItemsIntoPages(before, items, DEFAULT_FILTERS);

    // Same reference → React Query notify (and re-render) is skipped.
    // If this returned a new object, idle snapshots would churn the UI.
    expect(after).toBe(before);
    expect(found).toEqual(new Set(["a"]));
  });

  it("detects label changes structurally despite fresh object identity", () => {
    const before = data([conv("a", { labels: { x: "1" } })]);
    // A freshly-parsed frame always has a new labels object reference;
    // only a value difference should count as a change.
    const sameLabels = new Map<string, SessionListWireItem>([
      ["a", { id: "a", labels: { x: "1" } }],
    ]);
    const changedLabels = new Map<string, SessionListWireItem>([
      ["a", { id: "a", labels: { x: "2" } }],
    ]);

    // Equal labels by value → no change.
    expect(mergeItemsIntoPages(before, sameLabels, DEFAULT_FILTERS).data).toBe(before);
    // Different label value → row rewritten with the new labels.
    const { data: after } = mergeItemsIntoPages(before, changedLabels, DEFAULT_FILTERS);
    expect(after).not.toBe(before);
    expect(after!.pages[0].data[0].labels).toEqual({ x: "2" });
  });

  it("compares pull request summaries by value", () => {
    const pullRequest = {
      url: "https://github.com/acme/repo/pull/7",
      provider: "github",
      repository: "acme/repo",
      number: 7,
      state: "OPEN",
    };
    const before = data([
      conv("a", { pull_request: pullRequest, additional_pull_request_numbers: [3] }),
    ]);
    const same = new Map<string, SessionListWireItem>([
      ["a", { id: "a", pull_request: { ...pullRequest }, additional_pull_request_numbers: [3] }],
    ]);
    const merged = new Map<string, SessionListWireItem>([
      ["a", { id: "a", pull_request: { ...pullRequest, state: "MERGED" } }],
    ]);

    expect(mergeItemsIntoPages(before, same, DEFAULT_FILTERS).data).toBe(before);
    const unlinked = new Map<string, SessionListWireItem>([
      ["a", { id: "a", additional_pull_request_numbers: undefined }],
    ]);
    expect(
      mergeItemsIntoPages(before, unlinked, DEFAULT_FILTERS).data!.pages[0].data[0]
        .additional_pull_request_numbers,
    ).toBeUndefined();
    const { data: after } = mergeItemsIntoPages(before, merged, DEFAULT_FILTERS);
    expect(after!.pages[0].data[0].pull_request?.state).toBe("MERGED");
  });

  it("does not report ids absent from any page (structural additions)", () => {
    const before = data([conv("a")]);
    const items = new Map<string, SessionListWireItem>([
      ["a", { id: "a", title: "t" }],
      ["zzz", { id: "zzz", title: "new session" }],
    ]);

    const { found } = mergeItemsIntoPages(before, items, DEFAULT_FILTERS);

    // "zzz" isn't in the cache, so it's NOT found — the caller uses this
    // to trigger a refetch rather than guessing its sort position.
    expect(found.has("a")).toBe(true);
    expect(found.has("zzz")).toBe(false);
  });

  it("removes rows that no longer belong in the unarchived query", () => {
    const before = data([conv("a", { archived: false }), conv("b", { archived: false })]);
    const items = new Map<string, SessionListWireItem>([["a", { id: "a", archived: true }]]);

    const {
      data: after,
      found,
      needsRefetch,
    } = mergeItemsIntoPages(before, items, { includeArchived: false, searchQuery: "" });

    // A pushed archive delta must not leave the row visible in the
    // default sidebar query while the server refetch is in flight.
    expect(after!.pages[0].data.map((row) => row.id)).toEqual(["b"]);
    expect(found).toEqual(new Set(["a"]));
    expect(needsRefetch).toBe(true);
  });

  it("does not refetch on a runner_online-only push delta", () => {
    // runner_online is no longer a list membership / sort dimension — the
    // sidebar fetches one undifferentiated session list, so a liveness
    // change is patched into the visible row without forcing a server
    // reconciliation.
    const before = data([conv("a", { runner_online: true }), conv("b", { runner_online: true })]);
    const items = new Map<string, SessionListWireItem>([["a", { id: "a", runner_online: false }]]);

    const { data: after, needsRefetch } = mergeItemsIntoPages(before, items, DEFAULT_FILTERS);

    expect(after!.pages[0].data.map((row) => [row.id, row.runner_online])).toEqual([
      ["a", false],
      ["b", true],
    ]);
    expect(needsRefetch).toBe(false);
  });

  it("asks for a refetch when a searched row's title changes", () => {
    const before = data([conv("a", { title: "alpha" })]);
    const items = new Map<string, SessionListWireItem>([["a", { id: "a", title: "beta" }]]);

    const { data: after, needsRefetch } = mergeItemsIntoPages(before, items, {
      searchQuery: "alp",
      includeArchived: false,
    });

    // The local cache cannot know whether the server-side search still
    // matches via title or item content, so it patches the row then
    // reconciles with the filtered list endpoint.
    expect(after!.pages[0].data[0].title).toBe("beta");
    expect(needsRefetch).toBe(true);
  });

  it("reconciles when the next page's cursor row moves", () => {
    // Bumping the row "load more" fetches after would leave a stale cursor and
    // lift the sidebar's completeness watermark above every other row.
    const before: ConversationsInfiniteData = {
      pages: [
        {
          data: [conv("a", { updated_at: 3 }), conv("b", { updated_at: 2 })],
          first_id: "a",
          last_id: "b",
          has_more: true,
        },
      ],
      pageParams: [undefined],
    };
    const bump = (id: string) =>
      mergeItemsIntoPages(
        before,
        new Map<string, SessionListWireItem>([[id, { id, updated_at: 9 }]]),
        DEFAULT_FILTERS,
      ).needsRefetch;

    expect(bump("b")).toBe(true);
    expect(bump("a")).toBe(false);
    // A cursor the server filtered out of the page (a side chat) falls back to
    // the last loaded row, as the sidebar's boundary does.
    const filtered = { ...before, pages: [{ ...before.pages[0], last_id: "side_chat" }] };
    expect(
      mergeItemsIntoPages(
        filtered,
        new Map<string, SessionListWireItem>([["b", { id: "b", updated_at: 9 }]]),
        DEFAULT_FILTERS,
      ).needsRefetch,
    ).toBe(true);
    // In a created_at-ordered list an updated_at bump can't move the cursor.
    expect(
      mergeItemsIntoPages(
        before,
        new Map<string, SessionListWireItem>([["b", { id: "b", updated_at: 9 }]]),
        { ...DEFAULT_FILTERS, sortBy: "created_at" },
      ).needsRefetch,
    ).toBe(false);
    // With no further page there is no cursor to protect.
    const complete = { ...before, pages: [{ ...before.pages[0], has_more: false }] };
    expect(
      mergeItemsIntoPages(
        complete,
        new Map<string, SessionListWireItem>([["b", { id: "b", updated_at: 9 }]]),
        DEFAULT_FILTERS,
      ).needsRefetch,
    ).toBe(false);
  });

  it("patches an updated_at bump in place without a refetch", () => {
    const before = data([conv("a", { updated_at: 1 }), conv("b", { updated_at: 1 })]);
    const items = new Map<string, SessionListWireItem>([["b", { id: "b", updated_at: 2 }]]);

    const { data: after, needsRefetch } = mergeItemsIntoPages(before, items, DEFAULT_FILTERS);

    // Every list view sorts its loaded rows itself and a bump only moves a row
    // up, so the patched timestamp is all it needs. A refetch here would re-read
    // every list on each tick of every running session.
    expect(after!.pages[0].data[1].updated_at).toBe(2);
    expect(needsRefetch).toBe(false);
  });
});

describe("nullsToUndefined", () => {
  it("converts null values to undefined while keeping the keys", () => {
    const result = nullsToUndefined({ id: "a", runner_id: null, title: "kept" });

    // Key stays present so the merge's diff still sees the field as cleared;
    // if the key were dropped, an absent overlay couldn't clear the stale value.
    expect("runner_id" in result).toBe(true);
    expect(result.runner_id).toBeUndefined();
    // Non-null values pass through untouched.
    expect(result.title).toBe("kept");
  });

  it("keeps a null host_online, which means not host-bound rather than unobserved", () => {
    const result = nullsToUndefined({ id: "a", host_online: null, host_id: null });

    expect(result.host_online).toBeNull();
    expect(result.host_id).toBeUndefined();
  });

  it("converts a null permission_level to undefined (sidebar god-mode guard)", () => {
    // Sidebar treats permission_level === null as full access. A streamed null
    // must become undefined so a stream frame can never flip a row to owner.
    const result = nullsToUndefined({ id: "a", permission_level: null });

    expect(result.permission_level).toBeUndefined();
    expect(result.permission_level === null).toBe(false);
  });
});

describe("mergeItemsIntoPages project-filtered membership", () => {
  const alpha = filtersFromConversationQueryKey(
    ["conversations", "", true, "Alpha"],
    [{ id: "Alpha", name: "Alpha" }],
  );
  const unfiltered = filtersFromConversationQueryKey(["conversations", "", true]);

  it("evicts a moved row without a cached project list", () => {
    const before = data([conv("a", { project_id: "project-alpha" })]);
    const filters = filtersFromConversationQueryKey(["conversations", "", true, "Alpha"]);
    const { data: after, needsRefetch } = mergeItemsIntoPages(
      before,
      new Map([["a", { id: "a", project_id: "project-beta" }]]),
      filters,
    );
    expect(after!.pages[0].data).toEqual([]);
    expect(needsRefetch).toBe(true);
  });

  it("keeps an archived scope row when includeArchived is false", () => {
    const before = data([conv("a", { archived: true })]);
    const { data: after } = mergeItemsIntoPages(
      before,
      new Map([["a", { id: "a", title: "Updated" }]]),
      { searchQuery: "", includeArchived: false, visibility: "archived" },
    );
    expect(after!.pages[0].data).toEqual([expect.objectContaining({ id: "a", title: "Updated" })]);
  });

  it("evicts a row relabeled OUT of the selected project and flags a refetch", () => {
    const before = data([
      conv("a", { archived: true, project_id: "Alpha", labels: {} }),
      conv("b", { archived: true, project_id: "Alpha", labels: {} }),
    ]);
    // A push-delta moves `a` from Alpha to Beta (full row, new labels).
    const items = new Map<string, SessionListWireItem>([
      ["a", { id: "a", archived: true, project_id: "Beta", labels: {} }],
    ]);

    const { data: after, needsRefetch } = mergeItemsIntoPages(before, items, alpha);

    // `a` no longer belongs in the Alpha cache; `b` (still Alpha) stays.
    expect(after!.pages[0].data.map((c) => c.id)).toEqual(["b"]);
    expect(needsRefetch).toBe(true);
  });

  it("reports a row relabeled INTO a project so the filtered variants can reconcile", () => {
    // The row lives in the unfiltered archived variant; a session moved into
    // "Alpha" isn't in the Alpha-filtered cache yet, so only a server reconcile
    // can place it. The unfiltered list itself still holds it correctly.
    const before = data([conv("a", { archived: true, labels: {} })]);
    const items = new Map<string, SessionListWireItem>([
      ["a", { id: "a", archived: true, project_id: "Alpha", labels: {} }],
    ]);

    const { data: after, needsRefetch, changes } = mergeItemsIntoPages(before, items, unfiltered);

    expect(after!.pages[0].data.map((c) => c.id)).toEqual(["a"]);
    expect(needsRefetch).toBe(false);
    expect(changes.get("a")?.fields).toEqual(new Set(["project"]));
    expect(changes.get("a")?.row.project_id).toBe("Alpha");
  });

  it("patches labels no list filters on without a refetch or a membership change", () => {
    // A failing session gains, then loses, a server-written error label on
    // every turn; no list's membership or order reads it.
    const before = data([conv("a", { project_id: "Alpha", labels: {} })]);
    const items = new Map<string, SessionListWireItem>([
      [
        "a",
        {
          id: "a",
          project_id: "Alpha",
          labels: { "omnigent.last_task_error_code": "rate_limited" },
        },
      ],
    ]);

    const { data: after, needsRefetch, changes } = mergeItemsIntoPages(before, items, unfiltered);

    expect(after!.pages[0].data[0].labels["omnigent.last_task_error_code"]).toBe("rate_limited");
    expect(needsRefetch).toBe(false);
    expect(changes.size).toBe(0);
  });

  it("names each membership field a patch moves", () => {
    const before = data([conv("a", { labels: {} })]);
    const fieldsFor = (wire: Omit<SessionListWireItem, "id">) =>
      mergeItemsIntoPages(before, new Map([["a", { id: "a", ...wire }]]), unfiltered).changes.get(
        "a",
      )?.fields;

    expect(fieldsFor({ archived: true })).toEqual(new Set(["archived"]));
    expect(fieldsFor({ title: "renamed" })).toEqual(new Set(["title"]));
    expect(fieldsFor({ project_id: "proj_1" })).toEqual(new Set(["project"]));
    // A pin label no cached list filters on names no membership field.
    expect(fieldsFor({ labels: { "omnigent.pinned": "1" } })).toBeUndefined();
    expect(fieldsFor({ labels: { "omnigent.archived_at": "1" } })).toEqual(new Set(["archived"]));
    expect(fieldsFor({ labels: { "omnigent.side_chat": "1" } })).toEqual(new Set(["hidden"]));
  });

  it("refetches a list a row turned into a side chat in, since the server drops it", () => {
    const before = data([conv("a", { labels: {} })]);
    const items = new Map<string, SessionListWireItem>([
      ["a", { id: "a", labels: { "omnigent.side_chat": "1" } }],
    ]);

    expect(mergeItemsIntoPages(before, items, unfiltered).needsRefetch).toBe(true);
  });

  it("doesn't refetch an unsearched list for a title change", () => {
    const before = data([conv("a", { title: "old" })]);
    const items = new Map<string, SessionListWireItem>([["a", { id: "a", title: "new" }]]);

    expect(mergeItemsIntoPages(before, items, unfiltered).needsRefetch).toBe(false);
  });

  it("keeps a row whose project still matches when a non-label field changes", () => {
    const before = data([
      conv("a", { archived: true, status: "idle", project_id: "Alpha", labels: {} }),
    ]);
    const items = new Map<string, SessionListWireItem>([
      ["a", { id: "a", archived: true, status: "running", project_id: "Alpha", labels: {} }],
    ]);

    const { data: after, needsRefetch } = mergeItemsIntoPages(before, items, alpha);

    // Membership holds, so the row is patched in place (not evicted), and a
    // status-only change needs no server reconcile.
    expect(after!.pages[0].data.map((c) => c.id)).toEqual(["a"]);
    expect(after!.pages[0].data[0].status).toBe("running");
    expect(needsRefetch).toBe(false);
  });

  it("treats an empty-string project as 'all projects' (no membership constraint)", () => {
    // The contract: a falsy project is "all projects", not a distinct "unfiled"
    // slice (this list never requests unfiled). So gaining a label does NOT
    // evict the row — matching the request, which omits `project=` for "".
    const allProjects = filtersFromConversationQueryKey(["conversations", "", true, ""]);
    const before = data([conv("a", { archived: true, labels: {} })]);
    const items = new Map<string, SessionListWireItem>([
      ["a", { id: "a", archived: true, project_id: "Alpha", labels: {} }],
    ]);

    const { data: after } = mergeItemsIntoPages(before, items, allProjects);

    expect(after!.pages[0].data.map((c) => c.id)).toEqual(["a"]);
  });
});

describe("filtersFromConversationQueryKey", () => {
  it("parses current conversation query keys", () => {
    expect(filtersFromConversationQueryKey(["conversations", "needle", true])).toEqual({
      searchQuery: "needle",
      includeArchived: true,
    });
  });

  it("parses the project-filtered four-element key", () => {
    // The Archived picker appends `project`; the parser must accept it so the
    // rename overlay / push-delta merge don't throw when this variant is cached.
    expect(filtersFromConversationQueryKey(["conversations", "", true, "Design"])).toEqual({
      searchQuery: "",
      includeArchived: true,
      project: "Design",
    });
  });

  it("accepts creation-order caches for live updates and optimistic mutations", () => {
    expect(
      filtersFromConversationQueryKey(["conversations", "", false, null, "mine", "created_at"]),
    ).toEqual({
      searchQuery: "",
      includeArchived: false,
      project: undefined,
      visibility: "mine",
      // The sort order decides which field can move the pagination cursor.
      sortBy: "created_at",
    });
  });

  it("rejects non-canonical conversation query keys", () => {
    expect(() => filtersFromConversationQueryKey(["conversations", ""])).toThrow(
      "Invalid conversations query key",
    );
    // A non-string project element is malformed and must fail loudly.
    expect(() => filtersFromConversationQueryKey(["conversations", "", true, 5])).toThrow(
      "Invalid conversations query key",
    );
  });
});

describe("removeIdsFromPages", () => {
  it("drops matching rows and reports the removal", () => {
    const before = data([conv("a"), conv("b")], [conv("c")]);

    const { data: after, removed } = removeIdsFromPages(before, new Set(["b", "c"]));

    expect(removed).toBe(true);
    expect(after!.pages[0].data.map((r) => r.id)).toEqual(["a"]);
    expect(after!.pages[1].data).toEqual([]);
  });

  it("returns the same data reference when no id matched", () => {
    const before = data([conv("a")]);
    const { data: after, removed } = removeIdsFromPages(before, new Set(["missing"]));
    // No-op → identity preserved, no re-render.
    expect(after).toBe(before);
    expect(removed).toBe(false);
  });

  it("repairs a legacy row-ID cursor when its anchor is removed", () => {
    const before = data([conv("a"), conv("b"), conv("c")]);

    const { data: after } = removeIdsFromPages(before, new Set(["a", "c"]));

    // last_id is the `after=` anchor fetchNextPage sends; left at the
    // deleted id, the server's keyset lookup misses and the next page
    // comes back empty. first_id must track the same way.
    expect(after!.pages[0].first_id).toBe("b");
    expect(after!.pages[0].last_id).toBe("b");
  });

  it("nulls a deleted legacy row-ID cursor on an emptied page", () => {
    const before = data([conv("a")]);

    const { data: after } = removeIdsFromPages(before, new Set(["a"]));

    // Null (not the deleted id): getNextPageParam then stops paginating
    // until the next reconcile refetch, instead of anchoring on a row
    // the server can no longer resolve.
    expect(after!.pages[0].data).toEqual([]);
    expect(after!.pages[0].first_id).toBeNull();
    expect(after!.pages[0].last_id).toBeNull();
  });
});

describe("opaque cursors after cached filtering", () => {
  it.each([true, false])("preserves continuation metadata with has_more=%s", (hasMore) => {
    const before = data([conv("a"), conv("b")]);
    const cursor = "eyJvZmZzZXQiOjYwfQ==/+opaque";
    before.pages[0].last_id = cursor;
    before.pages[0].has_more = hasMore;
    const partial = removeIdsFromPages(before, new Set(["b"])).data!;
    expect(partial.pages[0]).toMatchObject({ last_id: cursor, has_more: hasMore });
    expect(partial.pages[0].data.map((r) => r.id)).toEqual(["a"]);
    const empty = removeIdsFromPages(partial, new Set(["a"])).data!;
    expect(empty.pages[0]).toMatchObject({ data: [], last_id: cursor, has_more: hasMore });
  });
});

describe("collectConversationIds", () => {
  it("unions ids across query variants and dedupes", () => {
    const base = data([conv("a"), conv("b")]);
    const connected = data([conv("b"), conv("c")]);
    const ids = collectConversationIds([base, undefined, connected]);
    // Dedupe across the base + connected variants; `undefined` (unfetched
    // query) contributes nothing rather than throwing.
    expect(new Set(ids)).toEqual(new Set(["a", "b", "c"]));
    expect(ids.length).toBe(3);
  });
});

describe("parseProjectSessionsQueryKey", () => {
  it.each(["updated_at", "created_at"])(
    "keeps sort and archive scope separate for %s",
    (sortBy) => {
      for (const archived of [false, true]) {
        expect(
          parseProjectSessionsQueryKey(["project-sessions", "archived", sortBy, archived]),
        ).toEqual({ project: "archived", sortBy, archived });
      }
    },
  );
  it("rejects ambiguous keys", () => {
    expect(() => parseProjectSessionsQueryKey(["project-sessions", "folder", "archived"])).toThrow(
      "Invalid project sessions query key",
    );
  });
});

describe("project-folder cache membership", () => {
  it.each([
    ["project-sessions", "proj", "updated_at", true],
    ["project-sessions", "proj", "created_at", true],
  ])("retains a renamed archive in %j and evicts it from live folders", (...archivedKey) => {
    const qc = new QueryClient();
    const row = conv("a", { archived: true });
    qc.setQueryData(archivedKey, data([row]));
    const liveKey = ["project-sessions", "proj", "updated_at", false];
    qc.setQueryData(liveKey, data([row]));

    overlayTitleIntoCaches(qc, "a", "Renamed");

    expect(qc.getQueryData<ConversationsInfiniteData>(archivedKey)!.pages[0].data).toEqual([
      { ...row, title: "Renamed" },
    ]);
    expect(qc.getQueryData<ConversationsInfiniteData>(liveKey)!.pages[0].data).toEqual([]);

    overlayArchivedIntoCaches(qc, "a", false);
    expect(qc.getQueryData<ConversationsInfiniteData>(archivedKey)!.pages[0].data).toEqual([]);
  });
});

describe("overlayArchivedIntoCaches", () => {
  it("flips the flag in an include-archived list and drops the row from a folder", () => {
    const qc = new QueryClient();
    // Sidebar/archived-view cache keeps archived rows (client filters them).
    qc.setQueryData(["conversations", "", true], data([conv("a"), conv("b")]));
    // Project folder is non-archived — an archived row no longer belongs.
    qc.setQueryData(["project-sessions", "proj", "updated_at", false], data([conv("a")]));

    overlayArchivedIntoCaches(qc, "a", true);

    const list = qc.getQueryData<ConversationsInfiniteData>(["conversations", "", true])!;
    expect(list.pages[0].data.find((c) => c.id === "a")!.archived).toBe(true);

    const folder = qc.getQueryData<ConversationsInfiniteData>([
      "project-sessions",
      "proj",
      "updated_at",
      false,
    ])!;
    expect(folder.pages[0].data.map((c) => c.id)).toEqual([]);
  });
});

describe("settleUpdatedAtIntoCaches", () => {
  it("writes the confirmed updated_at over an older one and keeps a newer one", () => {
    const qc = new QueryClient();
    qc.setQueryData(["conversations", "", true], data([conv("a", { updated_at: 5 })]));
    qc.setQueryData(["conversations", "", false], data([conv("a", { updated_at: 30 })]));
    qc.setQueryData(
      ["project-sessions", "proj", "updated_at", true],
      data([conv("a", { archived: true, updated_at: 5 })]),
    );

    settleUpdatedAtIntoCaches(qc, "a", 20);

    const updatedAt = (key: unknown[]) =>
      qc.getQueryData<ConversationsInfiniteData>(key)!.pages[0].data[0].updated_at;
    expect(updatedAt(["conversations", "", true])).toBe(20);
    expect(updatedAt(["conversations", "", false])).toBe(30);
    expect(updatedAt(["project-sessions", "proj", "updated_at", true])).toBe(20);
  });
});

describe("insertNewRowsIntoPages", () => {
  const candidate = (id: string, extra: Partial<Conversation> = {}) =>
    new Map<string, SessionListWireItem>([[id, { id, updated_at: 100, ...extra }]]);

  it("prepends a brand-new row to the top of page 0 and reports it inserted", () => {
    const before = data([conv("a"), conv("b")]);
    const { data: after, inserted } = insertNewRowsIntoPages(
      before,
      candidate("new"),
      DEFAULT_FILTERS,
    );
    expect(after!.pages[0].data.map((c) => c.id)).toEqual(["new", "a", "b"]);
    expect(after!.pages[0].first_id).toBe("new");
    expect(inserted.map((c) => c.id)).toEqual(["new"]);
  });

  it("skips a row already present (idempotent)", () => {
    const before = data([conv("new"), conv("a")]);
    const { data: after, inserted } = insertNewRowsIntoPages(
      before,
      candidate("new"),
      DEFAULT_FILTERS,
    );
    expect(after).toBe(before);
    expect(inserted).toHaveLength(0);
  });

  it("skips search-filtered lists (membership unknown)", () => {
    const before = data([conv("a")]);
    const { inserted } = insertNewRowsIntoPages(before, candidate("new"), {
      searchQuery: "hi",
      includeArchived: false,
    });
    expect(inserted).toHaveLength(0);
  });

  it("skips an archived row in a non-archived list", () => {
    const before = data([conv("a")]);
    const { inserted } = insertNewRowsIntoPages(before, candidate("new", { archived: true }), {
      searchQuery: "",
      includeArchived: false,
    });
    expect(inserted).toHaveLength(0);
  });

  it("never inserts a sub-agent/child session (parent_session_id set)", () => {
    const before = data([conv("a")]);
    const { inserted } = insertNewRowsIntoPages(
      before,
      candidate("child", { parent_session_id: "parent" }),
      DEFAULT_FILTERS,
    );
    expect(inserted).toHaveLength(0);
  });

  it("skips ids the caller excludes (e.g. a session being deleted)", () => {
    const before = data([conv("a")]);
    const { inserted } = insertNewRowsIntoPages(
      before,
      candidate("gone"),
      DEFAULT_FILTERS,
      (id) => id === "gone",
    );
    expect(inserted).toHaveLength(0);
  });

  it("infers ownership from the row when no viewer id is known", () => {
    const before = data([conv("a")]);
    const owned = candidate("new", { owner: "alice" });
    const mine = insertNewRowsIntoPages(before, owned, { ...DEFAULT_FILTERS, visibility: "mine" });
    expect(mine.inserted.map((c) => c.id)).toEqual(["new"]);
    const shared = insertNewRowsIntoPages(before, owned, {
      ...DEFAULT_FILTERS,
      visibility: "shared",
    });
    expect(shared.inserted).toHaveLength(0);
  });

  it("treats an ownerless row with a shared grant as shared, not mine", () => {
    const before = data([conv("a")]);
    const granted = candidate("new", { permission_level: 1 });
    const shared = insertNewRowsIntoPages(
      before,
      granted,
      { ...DEFAULT_FILTERS, visibility: "shared" },
      undefined,
      "alice",
    );
    expect(shared.inserted.map((c) => c.id)).toEqual(["new"]);
    const mine = insertNewRowsIntoPages(
      before,
      granted,
      { ...DEFAULT_FILTERS, visibility: "mine" },
      undefined,
      "alice",
    );
    expect(mine.inserted).toHaveLength(0);
  });

  it.each([
    [
      "between the rows of the first page",
      35,
      2,
      [
        ["p40", "new", "p30"],
        ["p20", "p10"],
      ],
    ],
    [
      "nowhere when it sorts onto a later page",
      15,
      2,
      [
        ["p40", "p30"],
        ["p20", "p10"],
      ],
    ],
    ["last on the only page when nothing follows", 5, 1, [["p40", "p30", "new"]]],
  ])("with a sort order, places a row %s", (_case, updatedAt, pageCount, expected) => {
    const pages = [
      [conv("p40", { updated_at: 40 }), conv("p30", { updated_at: 30 })],
      [conv("p20", { updated_at: 20 }), conv("p10", { updated_at: 10 })],
    ];
    const before = data(...pages.slice(0, pageCount));
    before.pages[0].has_more = pageCount > 1;
    const { data: after, inserted } = insertNewRowsIntoPages(
      before,
      candidate("new", { updated_at: updatedAt }),
      DEFAULT_FILTERS,
      undefined,
      undefined,
      (a, b) => b.updated_at - a.updated_at,
    );
    expect(after!.pages.map((page) => page.data.map((c) => c.id))).toEqual(expected);
    expect(inserted.map((c) => c.id)).toEqual(expected.flat().includes("new") ? ["new"] : []);
  });
});

describe("settleOpenSessionRow", () => {
  const key = ["conversation-backfill", "a"];

  it("skips a session with no fetched row", () => {
    const client = new QueryClient();
    const isFetching = vi.spyOn(client, "isFetching");

    settleOpenSessionRow(client, "a", { archived: true });

    expect(client.getQueryState(key)).toBeUndefined();
    expect(isFetching).not.toHaveBeenCalled();
  });

  it("patches only the given fields, keeping the owner", () => {
    const client = new QueryClient();
    client.setQueryData(key, conv("a", { owner: "teammate", archived: false }));

    settleOpenSessionRow(client, "a", { archived: true });
    settleOpenSessionRow(client, "a", { title: "Renamed", updated_at: 5 });

    expect(client.getQueryData(key)).toEqual(
      conv("a", { owner: "teammate", archived: true, title: "Renamed", updated_at: 5 }),
    );
  });
});

function session(overrides: Partial<Session> = {}): Session {
  return {
    id: "conv_fork",
    agentId: "ag_1",
    agentName: "hello",
    status: "idle",
    createdAt: 100,
    title: "Fork of My session",
    items: [],
    permissionLevel: 4,
    parentSessionId: null,
    subAgentName: null,
    kind: "default",
    ...overrides,
  };
}

describe("conversationRowFromSession", () => {
  it("maps a session snapshot onto the sidebar row shape", () => {
    const row = conversationRowFromSession(
      session({
        updatedAt: 150,
        labels: { k: "v" },
        hostId: "host_1",
        workspace: "/repo",
        gitBranch: "feat",
        projectId: "proj_1",
        harness: "codex",
        family: { id: "fam_1", representative_id: "conv_src", pinned: false },
      }),
    );
    expect(row).toMatchObject({
      id: "conv_fork",
      object: "conversation",
      title: "Fork of My session",
      created_at: 100,
      updated_at: 150,
      labels: { k: "v" },
      permission_level: 4,
      agent_id: "ag_1",
      agent_name: "hello",
      host_id: "host_1",
      workspace: "/repo",
      git_branch: "feat",
      parent_session_id: null,
      project_id: "proj_1",
      harness: "codex",
      family: { id: "fam_1", representative_id: "conv_src", pinned: false },
    });
    // A snapshot names no owner, so the row reads as the viewer's own.
    expect(row.owner).toBeUndefined();
  });

  it("falls back to created_at when the snapshot carries no updated_at", () => {
    const row = conversationRowFromSession(session());
    expect(row.updated_at).toBe(100);
    expect(row.labels).toEqual({});
    expect(row.project_id).toBeNull();
  });
});

describe("insertCreatedRowIntoCaches", () => {
  afterEach(() => clearRecentlyCreated());

  const ids = (qc: QueryClient, key: unknown[]) =>
    qc.getQueryData<ConversationsInfiniteData>(key)!.pages[0].data.map((c) => c.id);

  it("prepends the row to the unfiltered lists and arms the keep-alive", () => {
    const qc = new QueryClient();
    qc.setQueryData(["conversations", "", false], data([conv("old")]));
    qc.setQueryData(["conversations", "", false, null, "mine"], data([conv("old")]));
    // A search list and the archived tab can't place a brand-new row.
    qc.setQueryData(["conversations", "old", false], data([conv("old")]));
    qc.setQueryData(
      ["conversations", "", true, null, "archived"],
      data([conv("gone", { archived: true })]),
    );
    // Nor can another project's list or the shared tab hold a fork the viewer owns.
    qc.setQueryData(["conversations", "", true, "Alpha"], data([conv("old")]));
    qc.setQueryData(["conversations", "", false, null, "shared"], data([conv("theirs")]));

    qc.setQueryData(
      ["projects"],
      [
        { id: "Alpha", name: "Alpha" },
        { id: "Beta", name: "Beta" },
      ],
    );
    const row = conv("fork", { title: "Fork of old", project_id: "Beta", labels: {} });
    insertCreatedRowIntoCaches(qc, row);

    expect(ids(qc, ["conversations", "", false])).toEqual(["fork", "old"]);
    expect(ids(qc, ["conversations", "", false, null, "mine"])).toEqual(["fork", "old"]);
    expect(ids(qc, ["conversations", "old", false])).toEqual(["old"]);
    expect(ids(qc, ["conversations", "", true, null, "archived"])).toEqual(["gone"]);
    expect(ids(qc, ["conversations", "", true, "Alpha"])).toEqual(["old"]);
    expect(ids(qc, ["conversations", "", false, null, "shared"])).toEqual(["theirs"]);
    expect(recentlyCreatedSessions.get("fork")).toEqual(row);

    insertCreatedRowIntoCaches(qc, row);
    expect(ids(qc, ["conversations", "", false])).toEqual(["fork", "old"]);
  });
});

describe("markRecentlyCreated keep-alive window", () => {
  afterEach(() => {
    vi.useRealTimers();
    clearRecentlyCreated();
    setOmnigentHostConfig({});
  });

  const SECOND = 1_000;

  /**
   * Whether a row is kept. Above a window of 0, a row marked once counts as new exactly while
   * it's kept.
   */
  function kept(id: string): boolean {
    expect(isMarkedNew(id)).toBe(recentlyCreatedSessions.has(id));
    return recentlyCreatedSessions.has(id);
  }

  /** Mark a row, then report whether it is still kept after `ms`. */
  function keptAfter(ms: number): boolean {
    vi.useFakeTimers();
    markRecentlyCreated(conv("new"));
    vi.advanceTimersByTime(ms);
    return kept("new");
  }

  it.each<[number | undefined, number]>([
    [undefined, 60],
    [300, 300],
    [24 * 60 * 60, 60 * 60],
    [-5, 60],
    [Number.NaN, 60],
    [Number.POSITIVE_INFINITY, 60],
  ])("with a host window of %s, keeps a row for %i seconds", (secs, windowSecs) => {
    setOmnigentHostConfig({ sidebarCacheTtlSeconds: secs });
    expect(keptAfter(windowSecs * SECOND - 1)).toBe(true);
    vi.advanceTimersByTime(1);
    expect(kept("new")).toBe(false);
  });

  it("keeps no new row at a window of 0; rows already kept keep their expiry", () => {
    vi.useFakeTimers();
    markRecentlyCreated(conv("before"));
    vi.advanceTimersByTime(30 * SECOND);
    setOmnigentHostConfig({ sidebarCacheTtlSeconds: 0 });
    markRecentlyCreated(conv("after"));
    expect(recentlyCreatedSessions.has("after")).toBe(false);
    vi.advanceTimersByTime(30 * SECOND - 1);
    expect(recentlyCreatedSessions.has("before")).toBe(true);
    vi.advanceTimersByTime(1);
    expect(recentlyCreatedSessions.has("before")).toBe(false);
  });

  it("still counts a row marked at a window of 0 as new, until unmarked, cleared or 60 seconds pass", () => {
    vi.useFakeTimers();
    setOmnigentHostConfig({ sidebarCacheTtlSeconds: 0 });
    markRecentlyCreated(conv("new"));
    markRecentlyCreated(conv("undone"));
    expect(recentlyCreatedSessions.size).toBe(0);
    expect([isMarkedNew("new"), isMarkedNew("undone")]).toEqual([true, true]);
    unmarkRecentlyCreated("undone");
    expect(isMarkedNew("undone")).toBe(false);
    vi.advanceTimersByTime(60 * SECOND - 1);
    expect(isMarkedNew("new")).toBe(true);
    vi.advanceTimersByTime(1);
    expect(isMarkedNew("new")).toBe(false);
    markRecentlyCreated(conv("cleared"));
    clearRecentlyCreated();
    expect(isMarkedNew("cleared")).toBe(false);
  });

  it("reads the window on each create, so a new host value applies without a reload", () => {
    vi.useFakeTimers();
    markRecentlyCreated(conv("before"));
    setOmnigentHostConfig({ sidebarCacheTtlSeconds: 120 });
    markRecentlyCreated(conv("after"));
    vi.advanceTimersByTime(60 * SECOND);
    expect(kept("before")).toBe(false);
    expect(kept("after")).toBe(true);
  });

  it("keeps a row marked twice above a window of 0 new until its later mark ends", () => {
    vi.useFakeTimers();
    setOmnigentHostConfig({ sidebarCacheTtlSeconds: 300 });
    markRecentlyCreated(conv("new"));
    vi.advanceTimersByTime(100 * SECOND);
    markRecentlyCreated(conv("new"));
    vi.advanceTimersByTime(300 * SECOND - 1);
    expect(isMarkedNew("new")).toBe(true);
    vi.advanceTimersByTime(1);
    expect(isMarkedNew("new")).toBe(false);
  });

  it("doesn't end a kept row's new mark early when it's marked again at a window of 0", () => {
    vi.useFakeTimers();
    setOmnigentHostConfig({ sidebarCacheTtlSeconds: 300 });
    markRecentlyCreated(conv("new"));
    vi.advanceTimersByTime(100 * SECOND);
    setOmnigentHostConfig({ sidebarCacheTtlSeconds: 0 });
    markRecentlyCreated(conv("new"));
    vi.advanceTimersByTime(200 * SECOND - 1);
    expect(kept("new")).toBe(true);
    vi.advanceTimersByTime(1);
    expect(kept("new")).toBe(false);
  });

  it("doesn't let an earlier mark's timer end the row's next mark", () => {
    vi.useFakeTimers();
    setOmnigentHostConfig({ sidebarCacheTtlSeconds: 0 });
    markRecentlyCreated(conv("new"));
    vi.advanceTimersByTime(30 * SECOND);
    unmarkRecentlyCreated("new");
    markRecentlyCreated(conv("new"));
    vi.advanceTimersByTime(60 * SECOND - 1);
    expect(isMarkedNew("new")).toBe(true);
    vi.advanceTimersByTime(1);
    expect(isMarkedNew("new")).toBe(false);
  });
});
