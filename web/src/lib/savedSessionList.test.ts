import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import type * as HostModule from "./host";
import { getOmnigentPersistSessionList, setOmnigentHostConfig } from "./host";
import {
  readSavedSessionList,
  SAVED_SESSION_LIST_MAX_AGE_MS,
  SAVED_SESSION_LIST_MAX_ROWS,
  SAVED_SESSION_LIST_WRITE_DELAY_MS,
  saveSessionList,
  savedSessionListKey,
} from "./savedSessionList";
import { sessionRowsPage, type ScopeCacheData } from "./sidebarData";

const server = vi.hoisted(() => ({ identity: "server-a" as string | null, apiBase: "" }));
vi.mock("./host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => server.identity,
}));
vi.mock("./basePath", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getApiBasePath: () => server.apiBase,
}));

const LIST_KEY = ["conversations", "", false, null, "mine"];

function row(id: string, extra: Partial<Conversation> = {}): Conversation {
  return {
    id,
    object: "conversation",
    title: `Session ${id}`,
    created_at: 1,
    updated_at: 2,
    labels: {},
    permission_level: 4,
    ...extra,
  };
}

function listData(rows: Conversation[]): ScopeCacheData {
  return { pages: [sessionRowsPage(rows)], pageParams: [undefined], windowSize: rows.length };
}

const savedIds = (userId = "alice") => readSavedSessionList(userId)?.map((saved) => saved.id);
const savedListKeys = () =>
  Array.from({ length: localStorage.length }, (_, index) => localStorage.key(index)!).filter(
    (key) => key.startsWith("omnigent:session-list:v1:"),
  );
const pageHidden = () => window.dispatchEvent(new Event("pagehide"));

let client: QueryClient;
const stops: (() => void)[] = [];
function startSaving(userId: string | null = "alice") {
  stops.push(saveSessionList(client, LIST_KEY, userId, "updated_at"));
}

beforeEach(() => {
  localStorage.clear();
  server.identity = "server-a";
  server.apiBase = "";
  client = new QueryClient();
});

afterEach(() => {
  stops.splice(0).forEach((stop) => stop());
  client.clear();
  setOmnigentHostConfig({});
  vi.useRealTimers();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("saving the session list", () => {
  it("saves each change once the write delay passes, and at once when the page is hidden", () => {
    vi.useFakeTimers();
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    startSaving();
    client.setQueryData(LIST_KEY, listData([row("a")]));
    client.setQueryData(LIST_KEY, listData([row("b"), row("a")]));
    vi.advanceTimersByTime(SAVED_SESSION_LIST_WRITE_DELAY_MS - 1);
    expect(savedIds()).toBeUndefined();
    vi.advanceTimersByTime(1);
    expect(savedIds()).toEqual(["b", "a"]);
    expect(setItem).toHaveBeenCalledTimes(1);

    client.setQueryData(LIST_KEY, listData([row("c"), row("b"), row("a")]));
    Object.defineProperty(document, "visibilityState", { value: "hidden", configurable: true });
    try {
      document.dispatchEvent(new Event("visibilitychange"));
    } finally {
      Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
    }
    expect(savedIds()).toEqual(["c", "b", "a"]);
    client.setQueryData(LIST_KEY, listData([row("c")]));
    pageHidden();
    expect(savedIds()).toEqual(["c"]);
  });

  it("saves a list that loaded before saving started", () => {
    client.setQueryData(LIST_KEY, listData([row("a")]));
    startSaving();
    pageHidden();
    expect(savedIds()).toEqual(["a"]);
  });

  it("leaves out rows still being created and keeps the newest rows up to the cap", () => {
    startSaving();
    const rows = Array.from({ length: SAVED_SESSION_LIST_MAX_ROWS + 5 }, (_, index) =>
      row(`s${index}`, { updated_at: 1_000 - index }),
    );
    client.setQueryData(LIST_KEY, listData([row("temp:1", { provisional: true }), ...rows]));
    pageHidden();
    expect(savedIds()).toEqual(rows.slice(0, SAVED_SESSION_LIST_MAX_ROWS).map((saved) => saved.id));

    // A streamed update moves a row from beyond the cap to the top, in place.
    const bumped = rows.map((saved) =>
      saved.id === "s104" ? { ...saved, updated_at: 2_000 } : saved,
    );
    client.setQueryData(LIST_KEY, listData(bumped));
    pageHidden();
    expect(savedIds()).toEqual(["s104", ...rows.slice(0, 99).map((saved) => saved.id)]);

    // An older server returns other owners' sessions in this list too; the cap
    // must not let them crowd out the viewer's own, which is all the list shows.
    const othersNewer = Array.from({ length: SAVED_SESSION_LIST_MAX_ROWS }, (_, index) =>
      row(`bob${index}`, { owner: "bob", updated_at: 3_000 + index }),
    );
    client.setQueryData(
      LIST_KEY,
      listData([...othersNewer, row("own", { owner: "alice", updated_at: 1 })]),
    );
    pageHidden();
    expect(savedIds()).toEqual(["own"]);
  });

  it("keeps a created-order list in creation order", () => {
    stops.push(saveSessionList(client, LIST_KEY, "alice", "created_at"));
    client.setQueryData(
      LIST_KEY,
      listData([row("older", { created_at: 1, updated_at: 9 }), row("newer", { created_at: 5 })]),
    );
    pageHidden();
    expect(savedIds()).toEqual(["newer", "older"]);
  });

  it("keeps the saved copy when the list loses its data", async () => {
    startSaving();
    client.setQueryData(LIST_KEY, listData([row("a")]));
    pageHidden();
    await client.resetQueries({ queryKey: LIST_KEY });
    pageHidden();
    client.removeQueries({ queryKey: LIST_KEY });
    pageHidden();
    expect(savedIds()).toEqual(["a"]);
  });

  it("writes the pending change when saving stops", () => {
    startSaving();
    client.setQueryData(LIST_KEY, listData([row("a")]));
    stops.pop()?.();
    expect(savedIds()).toEqual(["a"]);
  });
});

describe("saved list scope", () => {
  it("keeps each viewer's list on each server apart", () => {
    startSaving("alice");
    client.setQueryData(LIST_KEY, listData([row("a")]));
    pageHidden();
    expect(savedIds("alice")).toEqual(["a"]);
    expect(readSavedSessionList("bob")).toBeNull();
    server.identity = "server-b";
    expect(readSavedSessionList("alice")).toBeNull();
    server.identity = "server-a";
    // Another deployment served under another API path on the same origin.
    server.apiBase = "/team-b";
    expect(readSavedSessionList("alice")).toBeNull();
    stops.splice(0).forEach((stop) => stop());
    startSaving("alice");
    client.setQueryData(LIST_KEY, listData([row("b")]));
    pageHidden();
    expect(savedIds("alice")).toEqual(["b"]);
    server.apiBase = "";
    expect(savedIds("alice")).toEqual(["a"]);
  });

  it.each([
    ["the viewer", "server-a", null],
    ["the server", null, "alice"],
  ])("neither reads nor writes while %s is unknown", (_unknown, serverIdentity, userId) => {
    server.identity = serverIdentity;
    expect(savedSessionListKey(userId)).toBeNull();
    startSaving(userId);
    client.setQueryData(LIST_KEY, listData([row("a")]));
    pageHidden();
    expect(localStorage.length).toBe(0);
    expect(readSavedSessionList(userId)).toBeNull();
  });

  it("removes another viewer's list for the same server when saving starts", () => {
    const bobHere = savedSessionListKey("bob")!;
    localStorage.setItem(bobHere, "{}");
    server.identity = "server-b";
    const aliceElsewhere = savedSessionListKey("alice")!;
    localStorage.setItem(aliceElsewhere, "{}");
    server.identity = "server-a";
    server.apiBase = "/team-b";
    const bobOnOtherPath = savedSessionListKey("bob")!;
    localStorage.setItem(bobOnOtherPath, "{}");
    server.apiBase = "";
    startSaving("alice");
    expect(localStorage.getItem(bobHere)).toBeNull();
    expect(localStorage.getItem(aliceElsewhere)).toBe("{}");
    expect(localStorage.getItem(bobOnOtherPath)).toBe("{}");
  });

  it("stops saving when the host switches servers, until saving starts again", () => {
    vi.useFakeTimers();
    startSaving();
    client.setQueryData(LIST_KEY, listData([row("a")]));
    server.identity = "server-b";
    vi.advanceTimersByTime(SAVED_SESSION_LIST_WRITE_DELAY_MS);
    stops.pop()?.();
    expect(localStorage.length).toBe(0);
    server.identity = "server-a";
    expect(readSavedSessionList("alice")).toBeNull();
  });
});

describe("reading a saved list", () => {
  const store = (entry: unknown) =>
    localStorage.setItem(savedSessionListKey("alice")!, JSON.stringify(entry));

  it("discards a list older than the maximum age", () => {
    const savedAt = 1_000_000;
    store({ version: 1, savedAt, rows: [row("a")] });
    expect(
      readSavedSessionList("alice", savedAt + SAVED_SESSION_LIST_MAX_AGE_MS)?.map((r) => r.id),
    ).toEqual(["a"]);
    expect(readSavedSessionList("alice", savedAt + SAVED_SESSION_LIST_MAX_AGE_MS + 1)).toBeNull();
    expect(localStorage.length).toBe(0);
  });

  it("discards a list saved in the future", () => {
    store({ version: 1, savedAt: Date.now() + 60_000, rows: [row("a")] });
    expect(readSavedSessionList("alice")).toBeNull();
    expect(localStorage.length).toBe(0);
  });

  it.each([
    ["unparseable JSON", "{not json"],
    ["another version", JSON.stringify({ version: 2, savedAt: Date.now(), rows: [] })],
    ["no rows", JSON.stringify({ version: 1, savedAt: Date.now() })],
    ["a row without an id", JSON.stringify({ version: 1, savedAt: Date.now(), rows: [{}] })],
    [
      "a row with a non-text label",
      JSON.stringify({
        version: 1,
        savedAt: Date.now(),
        rows: [row("a", { labels: { k: 1 } as never })],
      }),
    ],
    ...(
      [
        ["an object harness", { harness: {} }],
        ["a numeric status", { status: 3 }],
        ["a text archived flag", { archived: "yes" }],
        ["a numeric parent", { parent_session_id: 7 }],
        ["a family without an id", { family: { pinned: false } }],
        ["a pull request without a number", { pull_request: { url: "u", provider: "p" } }],
      ] as const
    ).map(([shape, fields]): [string, string] => [
      shape,
      JSON.stringify({
        version: 1,
        savedAt: Date.now(),
        // The bad field sits on one row of several; the whole copy goes.
        rows: [row("a"), { ...row("b"), ...fields }],
      }),
    ]),
  ])("ignores and removes %s", (_shape, raw) => {
    localStorage.setItem(savedSessionListKey("alice")!, raw);
    expect(readSavedSessionList("alice")).toBeNull();
    expect(localStorage.length).toBe(0);
  });

  it("accepts a row with every field a server sends", () => {
    store({
      version: 1,
      savedAt: Date.now(),
      rows: [
        {
          ...row("a", {
            family: { id: "fam", representative_id: null, pinned: true, pinned_at: "1" },
            owner: "alice",
            runner_id: null,
            host_id: "host_a",
            workspace: "/work/example",
            agent_id: "ag_1",
            agent_name: null,
            harness: "claude-native",
            pending_elicitations_count: 1,
            pending_elicitations_revision: 2,
            background_work_running: false,
            blocked_on: null,
            runner_online: true,
            host_online: null,
            git_branch: "feature/example",
            archived: false,
            comments_count: 0,
            comments_updated_at: null,
            pull_request: {
              url: "https://example.com/pull/1",
              provider: "github",
              provider_display: null,
              repository: "example/repo",
              number: 1,
              state: "OPEN",
              is_draft: false,
              state_checked_at: 1,
            },
            pull_requests_synced: true,
            shared_with_others: false,
            viewer_last_seen: null,
            viewer_unread: false,
            search_snippet: null,
            parent_session_id: null,
            project_id: "proj_1",
          }),
          // A status this client doesn't name.
          status: "waiting",
        },
      ],
    });
    expect(savedIds()).toEqual(["a"]);
  });

  it("accepts rows whose nullable fields a streamed update left unset", () => {
    store({
      version: 1,
      savedAt: Date.now(),
      rows: [{ ...row("a"), title: undefined, permission_level: undefined }],
    });
    expect(savedIds()).toEqual(["a"]);
  });

  it("survives storage that throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("denied");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    startSaving();
    client.setQueryData(LIST_KEY, listData([row("a")]));
    expect(pageHidden).not.toThrow();
    expect(readSavedSessionList("alice")).toBeNull();
  });
});

describe("turning saving off", () => {
  it("is on unless the host explicitly turns it off", () => {
    expect(getOmnigentPersistSessionList()).toBe(true);
    setOmnigentHostConfig({ persistSessionList: true });
    expect(getOmnigentPersistSessionList()).toBe(true);
    setOmnigentHostConfig({ persistSessionList: false });
    expect(getOmnigentPersistSessionList()).toBe(false);
  });

  it("removes saved lists and neither reads nor writes when the host turns it off", () => {
    startSaving();
    client.setQueryData(LIST_KEY, listData([row("a")]));
    pageHidden();
    stops.pop()?.();
    localStorage.setItem("unrelated", "kept");
    setOmnigentHostConfig({ persistSessionList: false });
    expect(readSavedSessionList("alice")).toBeNull();
    startSaving();
    expect(localStorage.length).toBe(1);
    client.setQueryData(LIST_KEY, listData([row("b")]));
    pageHidden();
    expect(localStorage.length).toBe(1);
    expect(localStorage.getItem("unrelated")).toBe("kept");
  });

  it("drops a pending write and the saved lists when the host turns saving off", () => {
    vi.useFakeTimers();
    startSaving();
    client.setQueryData(LIST_KEY, listData([row("a")]));
    pageHidden();
    client.setQueryData(LIST_KEY, listData([row("b")]));
    setOmnigentHostConfig({ persistSessionList: false });
    vi.advanceTimersByTime(SAVED_SESSION_LIST_WRITE_DELAY_MS);
    expect(savedListKeys()).toEqual([]);
  });
});
