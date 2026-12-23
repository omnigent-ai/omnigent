import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { showToast } from "@/components/ui/toast";
import { setOmnigentHostConfig } from "@/lib/host";
import {
  listSuggestions,
  updateSuggestion,
  type Suggestion,
  type SuggestionPage,
  type SuggestionUpdateResult,
} from "@/lib/proactiveInbox";
import type * as ProactiveInboxModule from "@/lib/proactiveInbox";
import * as identityModule from "@/lib/identity";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import { fakeSuggestionServer } from "@/test/fakeSuggestionServer";
import { useProactiveInbox } from "./useProactiveInbox";

vi.mock("@/lib/proactiveInbox", async (importActual) => ({
  ...(await importActual<typeof ProactiveInboxModule>()),
  listSuggestions: vi.fn(),
  updateSuggestion: vi.fn(),
}));
vi.mock("@/lib/identity", async (importActual) => ({
  ...(await importActual<typeof identityModule>()),
  authenticatedFetch: vi.fn(),
}));
vi.mock("./useViewerId", () => ({ useViewerId: () => "alice" }));
vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));

let client: QueryClient;
let enabled = true;
// `undefined` leaves the capability out, as an older server does.
let markAllAvailable: boolean | undefined;
let dismissAllAvailable: boolean | undefined;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={client}>
    <CapabilitiesProvider
      info={{
        ...FALLBACK_SERVER_INFO,
        inbox_items_available: enabled,
        ...(markAllAvailable === undefined ? {} : { inbox_mark_all_read: markAllAvailable }),
        ...(dismissAllAvailable === undefined ? {} : { inbox_dismiss_all: dismissAllAvailable }),
      }}
    >
      <RoutingProvider value={basenamedRouting("/")}>{children}</RoutingProvider>
    </CapabilitiesProvider>
  </QueryClientProvider>
);

/** The real request adapter behind the module mocks, for fetch-boundary tests. */
const realAdapter = await vi.importActual<typeof ProactiveInboxModule>("@/lib/proactiveInbox");

function useRealAdapter() {
  vi.mocked(listSuggestions).mockImplementation(realAdapter.listSuggestions);
  vi.mocked(updateSuggestion).mockImplementation(realAdapter.updateSuggestion);
}

const item: Suggestion = {
  id: "sug",
  kind: "info",
  title: "t",
  bodyMd: "b",
  links: [],
  actions: [],
  media: [],
  sourceSessionId: "s",
  agentId: "agent",
  status: "unread",
  resolution: "none",
  createdAt: 1,
};

function page(data: Suggestion[], unreadCount: number): SuggestionPage {
  return { data, nextCursor: null, unreadCount, unreadCountCapped: false };
}

/** The server's reply to a PATCH: the item, and the viewer's unread total after it. */
function saved(suggestion: Suggestion, unreadCount = 0): SuggestionUpdateResult {
  return { item: suggestion, unreadCount, unreadCountCapped: false };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } });
  enabled = true;
  markAllAvailable = undefined;
  dismissAllAvailable = undefined;
  setOmnigentHostConfig({ serverIdentity: "server-a" });
  vi.mocked(listSuggestions)
    .mockReset()
    .mockResolvedValue(page([item], 1));
  vi.mocked(updateSuggestion).mockReset();
  vi.mocked(showToast).mockReset();
});

afterEach(() => {
  cleanup();
  client.clear();
  setOmnigentHostConfig({});
});

it.each([
  ["absent", undefined],
  ["false", false],
])("offers no batch marking when the capability is %s", async (_name, capability) => {
  // WHY: an older server (capability absent) or one that turned the feature
  // off must not expose either batch control.
  markAllAvailable = capability;
  dismissAllAvailable = capability;
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toHaveLength(1));
  expect(result.current.canMarkAllRead).toBe(false);
  expect(result.current.canDismissAll).toBe(false);
});

it("stays off when the server does not offer suggestions to this caller", () => {
  enabled = false;
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });

  expect(result.current.items).toEqual([]);
  fireEvent.focus(window);
  expect(listSuggestions).not.toHaveBeenCalled();
});

it("refreshes on window focus even when the cached list is fresh", async () => {
  client.setDefaultOptions({ queries: { refetchOnWindowFocus: false, retry: false } });
  const { result } = renderHook(
    () => ({ sidebar: useProactiveInbox(true), page: useProactiveInbox(true) }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.sidebar.unreadCount).toBe(1));
  expect(listSuggestions).toHaveBeenCalledTimes(1);

  vi.mocked(listSuggestions).mockResolvedValue(page([item, { ...item, id: "new" }], 2));
  fireEvent.focus(window);

  await waitFor(() => expect(result.current.sidebar.unreadCount).toBe(2));
  expect(result.current.page.unreadCount).toBe(2);
  expect(listSuggestions).toHaveBeenCalledTimes(2);
});

it("polls every 60 seconds, but not while hidden", async () => {
  vi.useFakeTimers();
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  try {
    const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(result.current.unreadCount).toBe(1);
    expect(listSuggestions).toHaveBeenCalledTimes(1);

    await act(async () => vi.advanceTimersByTimeAsync(59_999));
    expect(listSuggestions).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(listSuggestions).toHaveBeenCalledTimes(2);

    visibility.mockReturnValue("hidden");
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(listSuggestions).toHaveBeenCalledTimes(2);
  } finally {
    visibility.mockRestore();
    vi.useRealTimers();
  }
});

it("does not let a poll that lands mid-update restore the old state", async () => {
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.unreadCount).toBe(1));

  // A poll that read the item before the dismissal reached the server.
  const stalePoll = deferred<SuggestionPage>();
  vi.mocked(listSuggestions).mockReturnValueOnce(stalePoll.promise);
  void act(() => void result.current.refetch());
  const pollSignal = vi.mocked(listSuggestions).mock.lastCall?.[2];
  const patch = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion).mockReturnValueOnce(patch.promise);

  act(() => void result.current.update("sug", { resolution: "not_now" }));
  expect(pollSignal?.aborted).toBe(true);
  expect(result.current.items).toEqual([]);
  expect(result.current.unreadCount).toBe(0);

  await act(async () => stalePoll.resolve(page([item], 1)));
  expect(result.current.items).toEqual([]);

  vi.mocked(listSuggestions).mockResolvedValue(page([], 0));
  await act(async () =>
    patch.resolve(saved({ ...item, status: "dismissed", resolution: "not_now" })),
  );
  await waitFor(() =>
    expect(listSuggestions).toHaveBeenLastCalledWith(
      null,
      ["unread", "read"],
      expect.objectContaining({ aborted: false }),
    ),
  );
  expect(result.current.items).toEqual([]);
});

it("stops a multi-page refresh only when the last Inbox reader leaves", async () => {
  const firstPage = { ...page([item], 1), nextCursor: "1:sug" };
  const list = vi
    .mocked(listSuggestions)
    .mockResolvedValueOnce(firstPage)
    .mockResolvedValueOnce(page([], 1));
  const sidebar = renderHook(() => useProactiveInbox(true), { wrapper });
  const inbox = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(inbox.result.current.hasNextPage).toBe(true));
  await act(() => inbox.result.current.fetchNextPage());
  expect(list).toHaveBeenCalledTimes(2);

  const poll = deferred<SuggestionPage>();
  list.mockClear().mockReturnValueOnce(poll.promise);
  fireEvent.focus(window);
  const signal = list.mock.lastCall?.[2];
  inbox.unmount();
  expect(signal?.aborted).toBe(false);
  sidebar.unmount();
  expect(signal?.aborted).toBe(true);

  // Even a transport that delivers a buffered response must not start the next page.
  await act(async () => poll.resolve(firstPage));
  expect(list).toHaveBeenCalledTimes(1);
});

it("pages with the server cursor for the requested states", async () => {
  vi.mocked(listSuggestions)
    .mockResolvedValueOnce({ ...page([], 1), nextCursor: "10:abc" })
    .mockResolvedValueOnce(page([item], 1));
  const { result } = renderHook(() => useProactiveInbox(true, ["unread"]), { wrapper });

  await waitFor(() => expect(result.current.hasNextPage).toBe(true));
  await act(() => result.current.fetchNextPage());

  expect(listSuggestions).toHaveBeenLastCalledWith("10:abc", ["unread"], expect.any(AbortSignal));
  await waitFor(() => expect(result.current.items).toEqual([item]));
});

it("keeps a suggestion resolved when an earlier read and a dismissal overlap", async () => {
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toEqual([item]));
  const read = deferred<SuggestionUpdateResult>();
  const dismiss = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion)
    .mockReturnValueOnce(read.promise)
    .mockReturnValueOnce(dismiss.promise);

  // Expanding marks the item read; the viewer dismisses it before that settles.
  act(() => void result.current.update("sug", { status: "read" }));
  act(() => void result.current.update("sug", { resolution: "not_relevant" }));
  expect(result.current.items).toEqual([]);
  // The dismissal waits for the read, so the server sees them in order.
  await waitFor(() => expect(updateSuggestion).toHaveBeenCalledTimes(1));
  await act(async () => {});
  expect(updateSuggestion).toHaveBeenCalledTimes(1);

  // The read's response says the item is open; it must not bring it back.
  await act(async () => read.resolve(saved({ ...item, status: "read" })));
  await waitFor(() => expect(updateSuggestion).toHaveBeenCalledTimes(2));
  expect(vi.mocked(updateSuggestion).mock.calls[1]).toEqual([
    "sug",
    { resolution: "not_relevant" },
  ]);
  expect(result.current.items).toEqual([]);

  vi.mocked(listSuggestions).mockResolvedValue(page([], 0));
  await act(async () =>
    dismiss.resolve(saved({ ...item, status: "dismissed", resolution: "not_relevant" })),
  );
  await waitFor(() => expect(listSuggestions).toHaveBeenCalledTimes(2));
  expect(result.current.items).toEqual([]);
  expect(result.current.unreadCount).toBe(0);
});

it("ignores a read mark on a suggestion the viewer already resolved", async () => {
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toEqual([item]));
  const dismiss = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion).mockReturnValueOnce(dismiss.promise);

  act(() => void result.current.update("sug", { resolution: "already_done" }));
  act(() => void result.current.update("sug", { status: "read" }));
  vi.mocked(listSuggestions).mockResolvedValue(page([], 0));
  await act(async () =>
    dismiss.resolve(saved({ ...item, status: "done", resolution: "already_done" })),
  );

  await waitFor(() => expect(listSuggestions).toHaveBeenCalledTimes(2));
  expect(updateSuggestion).toHaveBeenCalledTimes(1);
  expect(result.current.items).toEqual([]);
});

it("reports a failed update and reloads the list", async () => {
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toEqual([item]));
  vi.mocked(updateSuggestion).mockRejectedValueOnce(new Error("offline"));

  act(() => void result.current.update("sug", { resolution: "not_now" }));
  expect(result.current.items).toEqual([]);

  await waitFor(() => expect(showToast).toHaveBeenCalledOnce());
  // The server still has the item open, so the refetch shows it again.
  await waitFor(() => expect(result.current.items).toEqual([item]));
  expect(listSuggestions).toHaveBeenCalledTimes(2);
});

it("hands a failed update to the caller's onError instead of the toast", async () => {
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toEqual([item]));
  vi.mocked(updateSuggestion).mockRejectedValueOnce(new Error("offline"));
  const onError = vi.fn();

  let accepted: Promise<boolean> = Promise.resolve(true);
  act(() => {
    accepted = result.current.update("sug", { status: "read" }, { onError });
  });

  await expect(accepted).resolves.toBe(false);
  expect(onError).toHaveBeenCalledOnce();
  expect(showToast).not.toHaveBeenCalled();
});

it("sends the batch dismiss only after an in-flight explicit response settles", async () => {
  // The batch waits behind the viewer's queued PATCH, and the server's
  // open-only write keeps the accepted response while closing the rest.
  dismissAllAvailable = true;
  useRealAdapter();
  const other: Suggestion = { ...item, id: "other", createdAt: 0 };
  const fake = fakeSuggestionServer([item, other], identityModule.authenticatedFetch);
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toEqual([item, other]));
  fake.holdNextPatch();
  act(() => {
    void result.current.update("sug", { resolution: "action_taken", resolutionAction: 1 });
  });
  await waitFor(() => expect(fake.heldPatchCount).toBe(1));

  let outcome: Promise<string> = Promise.resolve("");
  act(() => {
    outcome = result.current.markAllRead(null, true);
  });
  // The batch waits for the viewer's PATCH; nothing is on the wire yet.
  expect(fake.requests.some((request) => request.url.endsWith("/mark-read"))).toBe(false);

  fake.releaseHeldPatches();
  await expect(outcome).resolves.toBe("done");
  const batch = fake.requests.find((request) => request.url.endsWith("/mark-read"));
  expect(batch?.body).toEqual({ dismiss: true });
  // The accepted action stands, with its action index.
  expect(fake.state.get("sug")).toMatchObject({
    status: "done",
    resolution: "action_taken",
    resolutionAction: 1,
  });
  expect(fake.state.get("other")).toMatchObject({ status: "dismissed", resolution: "not_now" });
  await waitFor(() => expect(result.current.items).toEqual([]));
  expect(result.current.unreadCount).toBe(0);
});

it("continues capped runs from the saved cursor until a pass reaches the oldest item", async () => {
  // WHY: an agent's capped run leaves its cursor, so the next click continues
  // instead of closing the same batches again; a resumed pass reaching the
  // oldest makes one more pass from the newest before reporting done. Other
  // agents' items interleave in the keyset order and are never closed.
  dismissAllAvailable = true;
  useRealAdapter();
  const agentId = "b".repeat(32);
  // The other agent's items interleave one per four of this agent's, so each
  // batch walks past a non-matching row and the owed restart pass still fits
  // in one click's budget.
  const records: Suggestion[] = [];
  let tick = 1_000;
  const push = (id: string, owner: string) => {
    tick -= 1;
    records.push({ ...item, id, agentId: owner, createdAt: tick });
  };
  for (let index = 1; index <= 41; index += 1) {
    push(`agent_${index}`, agentId);
    if (index % 4 === 0 && index < 41) {
      push(`other_${index / 4}`, "c".repeat(32));
    }
  }
  const fake = fakeSuggestionServer(records, identityModule.authenticatedFetch, {
    pageSize: 100,
    markReadLimit: 2,
  });
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toHaveLength(51));

  const run = () => {
    let outcome: Promise<string> = Promise.resolve("");
    act(() => {
      outcome = result.current.markAllRead(agentId, true);
    });
    return outcome;
  };

  // Each two-row batch matches one of the agent's items and walks past an
  // interleaved other-agent item; the 20-batch budget stops partway.
  await expect(run()).resolves.toBe("partial");
  const dismissedForAgent = () =>
    [...fake.state.values()].filter(
      (record) => record.agentId === agentId && record.status === "dismissed",
    );
  expect(dismissedForAgent().length).toBeGreaterThan(0);
  expect(
    [...fake.state.values()].filter(
      (record) => record.agentId !== agentId && record.status !== "unread",
    ),
  ).toHaveLength(0);

  // The next clicks resume after the saved cursor — closing the agent's
  // remaining items and walking past the other agents' open ones — until a
  // pass reaches the oldest item. A newer matching item appears above the
  // saved cursor meanwhile: the resumed pass cannot reach it, so the fresh
  // pass after the run completes does, walking the closed history again.
  tick -= 1;
  fake.state.set("agent_new", {
    ...item,
    id: "agent_new",
    agentId,
    createdAt: tick + 1_000,
    status: "unread",
    resolution: "none",
  });
  const allAgentItems = () =>
    [...fake.state.values()].filter(
      (record) => record.agentId === agentId && record.status === "dismissed",
    ).length;
  let outcome = "";
  for (let click = 0; click < 6; click += 1) {
    // oxlint-disable-next-line no-await-in-loop -- Each click's batches must settle before the next resume.
    outcome = await run();
    if (outcome === "done" && allAgentItems() === 42) break;
  }
  expect(outcome).toBe("done");
  for (let index = 1; index <= 41; index += 1) {
    expect(fake.state.get(`agent_${index}`)).toMatchObject({
      status: "dismissed",
      resolution: "not_now",
    });
  }
  // The newer item above the saved cursor was reached by the fresh pass.
  expect(fake.state.get("agent_new")).toMatchObject({
    status: "dismissed",
    resolution: "not_now",
  });
  for (let index = 1; index <= 10; index += 1) {
    expect(fake.state.get(`other_${index}`)).toMatchObject({ status: "unread" });
  }
  const batches = fake.requests.filter((request) => request.url.endsWith("/mark-read"));
  expect(batches[0]?.body).toEqual({ agent_id: agentId, dismiss: true });
});

it("marks the All tab's legacy batch read across batches until the walk reaches its end", async () => {
  // WHY: the legacy All-tab run has no saved cursor, but it must still keep
  // requesting batches while the reply's next_cursor is non-null — with the
  // server's 100-row batch limit and 101 unread rows, one click needs two
  // batches.
  markAllAvailable = true;
  dismissAllAvailable = false;
  useRealAdapter();
  const records: Suggestion[] = [];
  for (let index = 1; index <= 101; index += 1) {
    records.push({ ...item, id: `sug_${index}`, createdAt: 200 - index });
  }
  const fake = fakeSuggestionServer(records, identityModule.authenticatedFetch, {
    pageSize: 200,
    markReadLimit: 100,
  });
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toHaveLength(101));

  let outcome: Promise<string> = Promise.resolve("");
  act(() => {
    outcome = result.current.markAllRead(null, false);
  });
  await expect(outcome).resolves.toBe("done");
  const batches = fake.requests.filter((request) => request.url.endsWith("/mark-read"));
  expect(batches).toHaveLength(2);
  expect(batches.every((request) => request.body?.dismiss === undefined)).toBe(true);
  const unreadLeft = [...fake.state.values()].filter((record) => record.status === "unread");
  expect(unreadLeft).toHaveLength(0);
});

it("resumes the advisor's legacy mark-read cursor across clicks until it reaches the agent's item", async () => {
  // WHY: the agent-scoped mark-read walk can sit behind more batches of other
  // agents' unread rows than one click's budget allows; its saved cursor must
  // survive into the next click instead of restarting from the newest. A
  // resumed walk that reaches its end still owes a fresh pass in the same
  // click: an advisor item posted above the saved cursor must not survive
  // the run.
  markAllAvailable = true;
  dismissAllAvailable = false;
  useRealAdapter();
  const agentId = "b".repeat(32);
  const records: Suggestion[] = [];
  let tick = 200;
  for (let index = 1; index <= 19; index += 1) {
    tick -= 1;
    records.push({ ...item, id: `other_${index}`, agentId: "c".repeat(32), createdAt: tick });
  }
  tick -= 1;
  records.push({ ...item, id: "sug_advisor", agentId, createdAt: tick });
  tick -= 1;
  records.push({ ...item, id: "sug_advisor_old", agentId, createdAt: tick });
  const fake = fakeSuggestionServer(records, identityModule.authenticatedFetch, {
    pageSize: 100,
    markReadLimit: 1,
  });
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toHaveLength(21));

  const run = () => {
    let outcome: Promise<string> = Promise.resolve("");
    act(() => {
      outcome = result.current.markAllRead(agentId, false);
    });
    return outcome;
  };
  // Click 1 spends its 20 batches on other agents' rows and the first advisor
  // item, stopping at the saved cursor on sug_advisor.
  await expect(run()).resolves.toBe("partial");
  expect(fake.state.get("sug_advisor")).toMatchObject({ status: "read" });
  expect(fake.state.get("sug_advisor_old")).toMatchObject({ status: "unread" });

  // An advisor item lands above the saved cursor. Click 2 resumes from the
  // saved cursor — its first request's `after` is click 1's last cursor —
  // finishes the resumed walk on sug_advisor_old, then starts the fresh pass
  // this click still owes: it marks the new advisor item and runs out of
  // budget on the other agents' unread rows.
  fake.state.set("sug_advisor_new", {
    ...item,
    id: "sug_advisor_new",
    agentId,
    createdAt: 300,
    status: "unread",
    resolution: "none",
  });
  const batches = fake.requests.filter((request) => request.url.endsWith("/mark-read"));
  await expect(run()).resolves.toBe("partial");
  const click2 = fake.requests
    .filter((request) => request.url.endsWith("/mark-read"))
    .slice(batches.length);
  expect(click2).toHaveLength(20);
  expect(click2[0]?.body?.after).toBe("180:sug_advisor");
  expect(fake.state.get("sug_advisor_new")).toMatchObject({ status: "read" });
  expect(fake.state.get("sug_advisor_old")).toMatchObject({ status: "read" });
  for (let index = 1; index <= 19; index += 1) {
    expect(fake.state.get(`other_${index}`)).toMatchObject({ status: "unread" });
  }

  // Click 3 finishes the resumed walk, runs the fresh pass it owes, and both
  // reach the end: the fresh pass covers the remaining unread rows exactly
  // within the budget and reports done.
  const outcome3 = await run();
  const click3 = fake.requests.filter((request) => request.url.endsWith("/mark-read")).slice(40);
  console.log("PROBE c3 count", click3.length, "outcome3", outcome3);

  expect(outcome3).toBe("done");
  for (let index = 1; index <= 19; index += 1) {
    expect(fake.state.get(`other_${index}`)).toMatchObject({ status: "unread" });
  }
  expect(batches[0]?.body).toEqual({ agent_id: agentId });
});

it("keeps a multi-batch catch-up's newer_than fixed across its batches and clicks", async () => {
  // WHY: a catch-up bounded by the pass's top can need several batches; each
  // one must send the same newer_than while walking older, or the range
  // empties after the first batch and the items between the bound and the
  // cursor are skipped. A catch-up resumed from an earlier click that
  // reaches its end also owes a fresh catch-up in the new click: its
  // remaining rows may match nothing while an item posted above its saved
  // top is still open.
  dismissAllAvailable = true;
  useRealAdapter();
  const agentId = "b".repeat(32);
  const records: Suggestion[] = [];
  let tick = 1_000;
  for (let index = 1; index <= 20; index += 1) {
    tick -= 1;
    records.push({ ...item, id: `agent_${index}`, agentId, createdAt: tick });
  }
  // The 18 other-agent rows make click 2's resumed main walk spend 18 of the
  // 20 batches, so its catch-up crosses the cap after closing two items.
  for (let index = 1; index <= 18; index += 1) {
    tick -= 1;
    records.push({ ...item, id: `other_${index}`, agentId: "c".repeat(32), createdAt: tick });
  }
  const fake = fakeSuggestionServer(records, identityModule.authenticatedFetch, {
    pageSize: 100,
    markReadLimit: 1,
  });
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toHaveLength(38));

  const run = () => {
    let outcome: Promise<string> = Promise.resolve("");
    act(() => {
      outcome = result.current.markAllRead(agentId, true);
    });
    return outcome;
  };
  // Click 1 closes the agent's 20 items — the pass's top is agent_1's key —
  // and runs out of budget before reaching the oldest row.
  await expect(run()).resolves.toBe("partial");
  expect(fake.state.get("agent_1")).toMatchObject({ status: "dismissed" });
  const passTop = `${1_000 - 1}:agent_1`;

  // Two agent items and one other-agent item land above the saved top.
  // Click 2's resumed main tail matches nothing, its catch-up closes the two
  // agent items with the same newer_than, and the budget runs out mid-
  // catch-up.
  fake.state.set("agent_post_1", {
    ...item,
    id: "agent_post_1",
    agentId,
    createdAt: 2_000,
    status: "unread",
    resolution: "none",
  });
  fake.state.set("agent_post_2", {
    ...item,
    id: "agent_post_2",
    agentId,
    createdAt: 1_999,
    status: "unread",
    resolution: "none",
  });
  fake.state.set("other_post", {
    ...item,
    id: "other_post",
    agentId: "c".repeat(32),
    createdAt: 1_998,
    status: "unread",
    resolution: "none",
  });
  const before = fake.requests.filter((request) => request.url.endsWith("/mark-read")).length;
  await expect(run()).resolves.toBe("partial");
  const click2 = fake.requests
    .filter((request) => request.url.endsWith("/mark-read"))
    .slice(before);
  expect(click2).toHaveLength(20);
  expect(fake.state.get("agent_post_1")).toMatchObject({ status: "dismissed" });
  expect(fake.state.get("agent_post_2")).toMatchObject({ status: "dismissed" });
  expect(fake.state.get("other_post")).toMatchObject({ status: "unread" });
  // The catch-up's batches kept the pass's top as their newer_than.
  const catchUpBodies = click2
    .filter((request) => request.body?.newer_than !== undefined)
    .map((request) => request.body?.newer_than);
  expect(catchUpBodies).toEqual([passTop, passTop]);

  // An agent item lands above the catch-up's saved top (agent_post_1's key).
  // Click 3's resumed catch-up suffix matches only the other-agent row, so
  // the old completion rule would report done with agent_post_4 open; the
  // fresh catch-up it owes closes agent_post_4 and the run then reports
  // done.
  fake.state.set("agent_post_4", {
    ...item,
    id: "agent_post_4",
    agentId,
    createdAt: 2_001,
    status: "unread",
    resolution: "none",
  });
  await expect(run()).resolves.toBe("done");
  expect(fake.state.get("agent_post_4")).toMatchObject({
    status: "dismissed",
    resolution: "not_now",
  });
  expect(fake.state.get("other_post")).toMatchObject({ status: "unread" });
  for (let index = 1; index <= 18; index += 1) {
    expect(fake.state.get(`other_${index}`)).toMatchObject({ status: "unread" });
  }
  const agentItems = [...fake.state.values()].filter(
    (record) => record.agentId === agentId && record.status !== "dismissed",
  );
  expect(agentItems).toHaveLength(0);
  // Click 3's fresh catch-up was bounded by the resumed catch-up's top.
  const click3 = fake.requests
    .filter((request) => request.url.endsWith("/mark-read"))
    .slice(before + 20);
  expect(click3.map((request) => request.body?.newer_than)).toEqual([
    passTop,
    "2000:agent_post_1",
    "2001:agent_post_4",
  ]);
});

it("keeps the All-tab dismiss cursor separate and finishes its pass across clicks", async () => {
  // WHY: the All tab's dismiss walk scans closed history, so a capped run
  // must leave a continuation cursor for the All scope too — a fresh pass
  // from the newest would re-walk the rows the budget already spent and
  // never reach the tail. Closed items interleave with open ones; a new item
  // posted after a completed pass is caught by the next pass's fresh walk.
  dismissAllAvailable = true;
  useRealAdapter();
  const records: Suggestion[] = [];
  let tick = 1_000;
  for (let index = 1; index <= 30; index += 1) {
    tick -= 1;
    records.push({
      ...item,
      id: `sug_${index}`,
      createdAt: tick,
      // Every third item is already closed history.
      ...(index % 3 === 0 ? { status: "dismissed" as const, resolution: "not_now" as const } : {}),
    });
  }
  const fake = fakeSuggestionServer(records, identityModule.authenticatedFetch, {
    pageSize: 100,
    markReadLimit: 1,
  });
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items.length).toBeGreaterThan(0));

  const run = () => {
    let outcome: Promise<string> = Promise.resolve("");
    act(() => {
      outcome = result.current.markAllRead(null, true);
    });
    return outcome;
  };
  const openCount = () =>
    [...fake.state.values()].filter((record) => record.status !== "dismissed").length;
  const dismissedCount = () =>
    [...fake.state.values()].filter((record) => record.status === "dismissed").length;

  // Pass boundary 1: the budget runs out partway through the open rows —
  // some open, some closed history.
  await expect(run()).resolves.toBe("partial");
  expect(dismissedCount()).toBeGreaterThan(0);

  // Pass boundary 2: the resumed click finishes the pass — every item that
  // was open at the pass's start is dismissed.
  await expect(run()).resolves.toBe("done");
  expect(openCount()).toBe(0);
  expect(dismissedCount()).toBe(30);

  // A new item posted after the completed pass: the next pass's fresh walk
  // closes it first, then walks the closed history; the budget runs out
  // again (remaining history is not remaining work — the next click
  // finishes the walk and reports done).
  tick -= 1;
  fake.state.set("sug_new", {
    ...item,
    id: "sug_new",
    createdAt: tick + 1_000,
    status: "unread",
    resolution: "none",
  });
  await expect(run()).resolves.toBe("partial");
  expect(fake.state.get("sug_new")).toMatchObject({ status: "dismissed" });
  expect(openCount()).toBe(0);
  expect(dismissedCount()).toBe(31);
  await expect(run()).resolves.toBe("done");
  expect(openCount()).toBe(0);
  // Every batch was a dismiss batch on the All scope.
  const batches = fake.requests.filter((request) => request.url.endsWith("/mark-read"));
  expect(batches.every((request) => request.body?.dismiss === true)).toBe(true);
});

it("keeps a dismissal queued behind a held batch from subtracting again on a list that never loaded it", async () => {
  // The batch targets agent b, which owns the item; the Done list holds
  // neither item but carries the same unread total. A dismissal queued behind
  // the held batch must not subtract any list's total twice, and the batch —
  // not the queued PATCH — is what closes the target.
  dismissAllAvailable = true;
  useRealAdapter();
  const target = { ...item, agentId: "b".repeat(32) };
  const theirs: Suggestion = { ...item, id: "theirs", agentId: "another", createdAt: 0 };
  const fake = fakeSuggestionServer([target, theirs], identityModule.authenticatedFetch);
  const { result } = renderHook(
    () => ({ all: useProactiveInbox(true), done: useProactiveInbox(true, ["done"]) }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.all.items).toEqual([target, theirs]));
  await waitFor(() => expect(result.current.done.unreadCount).toBe(2));

  fake.holdMarkReads();
  let bulk: Promise<string> = Promise.resolve("");
  act(() => {
    bulk = result.current.all.markAllRead("b".repeat(32), true);
  });
  act(() => {
    void result.current.all.update("sug", { resolution: "not_now" });
  });
  expect(result.current.all.unreadCount).toBe(1);
  expect(result.current.done.unreadCount).toBe(1);

  // Hold the queued PATCH too, so the batch's own transition is observable.
  fake.holdNextPatch();
  fake.releaseHeldMarkReads();
  await waitFor(() => expect(fake.heldPatchCount).toBe(1));
  // The batch — not the still-held PATCH — closed the target.
  expect(fake.state.get("sug")).toMatchObject({ status: "dismissed", resolution: "not_now" });
  expect(result.current.all.unreadCount).toBe(1);
  expect(result.current.done.unreadCount).toBe(1);

  // The queued PATCH then replaces the reason without moving any total twice.
  fake.releaseHeldPatches();
  await expect(bulk).resolves.toBe("done");
  expect(fake.state.get("sug")).toMatchObject({ status: "dismissed", resolution: "not_now" });
  expect(fake.state.get("theirs")).toMatchObject({ status: "unread" });
  await waitFor(() => expect(result.current.all.items).toEqual([theirs]));
  expect(result.current.all.unreadCount).toBe(1);
  expect(result.current.done.unreadCount).toBe(1);
});

it("keeps the item when the update and the recovery fetch both fail", async () => {
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toEqual([item]));
  vi.mocked(updateSuggestion).mockRejectedValueOnce(new Error("offline"));
  vi.mocked(listSuggestions).mockRejectedValueOnce(new Error("offline"));

  act(() => void result.current.update("sug", { resolution: "not_now" }));
  expect(result.current.items).toEqual([]);

  await waitFor(() => expect(showToast).toHaveBeenCalledOnce());
  // The server still has the item open; the card comes back so the viewer can retry.
  await waitFor(() => expect(result.current.items).toEqual([item]));
  await waitFor(() => expect(result.current.unreadCount).toBe(1));
});

it("lists only the requested states after a read mark", async () => {
  vi.mocked(updateSuggestion).mockReturnValue(new Promise(() => {}));
  const { result } = renderHook(() => useProactiveInbox(true, ["unread"]), { wrapper });
  await waitFor(() => expect(result.current.items).toEqual([item]));

  act(() => void result.current.update("sug", { status: "read" }));

  expect(result.current.items).toEqual([]);
});

it.each(["fails", "hangs"])(
  "keeps a dismissal when a poll started during the PATCH carries the old item and the refetch %s",
  async (refetchOutcome) => {
    const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
    await waitFor(() => expect(result.current.unreadCount).toBe(1));
    const patch = deferred<SuggestionUpdateResult>();
    vi.mocked(updateSuggestion).mockReturnValueOnce(patch.promise);

    act(() => void result.current.update("sug", { resolution: "not_now" }));
    await waitFor(() => expect(updateSuggestion).toHaveBeenCalledOnce());
    // A poll that read the item before the server applied the dismissal lands
    // while the PATCH is still in flight.
    vi.mocked(listSuggestions).mockResolvedValueOnce(page([item], 1));
    await act(async () => void (await result.current.refetch()));
    expect(result.current.items).toEqual([]);

    if (refetchOutcome === "fails") {
      vi.mocked(listSuggestions).mockRejectedValue(new Error("offline"));
    } else {
      vi.mocked(listSuggestions).mockReturnValue(new Promise(() => {}));
    }
    await act(async () =>
      patch.resolve(saved({ ...item, status: "dismissed", resolution: "not_now" })),
    );
    await waitFor(() => expect(listSuggestions).toHaveBeenCalledTimes(3));

    expect(result.current.items).toEqual([]);
    expect(result.current.unreadCount).toBe(0);
  },
);

it("drops a poll still in flight when the PATCH settles", async () => {
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.unreadCount).toBe(1));
  const patch = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion).mockReturnValueOnce(patch.promise);
  act(() => void result.current.update("sug", { resolution: "not_now" }));
  await waitFor(() => expect(updateSuggestion).toHaveBeenCalledOnce());
  const stalePoll = deferred<SuggestionPage>();
  vi.mocked(listSuggestions).mockReturnValueOnce(stalePoll.promise);
  void act(() => void result.current.refetch());

  vi.mocked(listSuggestions).mockReturnValue(new Promise(() => {}));
  await act(async () =>
    patch.resolve(saved({ ...item, status: "dismissed", resolution: "not_now" })),
  );
  await act(async () => stalePoll.resolve(page([item], 1)));

  expect(result.current.items).toEqual([]);
  expect(result.current.unreadCount).toBe(0);
});

it("restores the last confirmed state when overlapping updates both fail", async () => {
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toEqual([item]));
  const read = deferred<SuggestionUpdateResult>();
  const dismiss = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion)
    .mockReturnValueOnce(read.promise)
    .mockReturnValueOnce(dismiss.promise);

  // Expanding marks the item read; the viewer dismisses it before that settles.
  act(() => void result.current.update("sug", { status: "read" }));
  act(() => void result.current.update("sug", { resolution: "not_now" }));
  expect(result.current.items).toEqual([]);

  // Both PATCHes fail, and so does the recovery fetch: the server never saw either.
  vi.mocked(listSuggestions).mockRejectedValue(new Error("offline"));
  await act(async () => read.reject(new Error("offline")));
  await waitFor(() => expect(updateSuggestion).toHaveBeenCalledTimes(2));
  expect(result.current.items).toEqual([]);
  await act(async () => dismiss.reject(new Error("offline")));
  await waitFor(() => expect(showToast).toHaveBeenCalledTimes(2));

  // Not the optimistic read mark: the item is unread, as the server has it.
  await waitFor(() => expect(result.current.items).toEqual([item]));
  expect(result.current.unreadCount).toBe(1);
});

it("restores the state the server confirmed, not the one before it, when a later update fails", async () => {
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.items).toEqual([item]));
  const read = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion)
    .mockReturnValueOnce(read.promise)
    .mockRejectedValueOnce(new Error("offline"));

  act(() => void result.current.update("sug", { status: "read" }));
  act(() => void result.current.update("sug", { resolution: "not_now" }));
  vi.mocked(listSuggestions).mockRejectedValue(new Error("offline"));
  await act(async () => read.resolve(saved({ ...item, status: "read" })));
  await waitFor(() => expect(showToast).toHaveBeenCalledOnce());

  // The read reached the server; only the dismissal is undone, leaving no
  // resolution behind.
  await waitFor(() =>
    expect(result.current.items.map((entry) => [entry.id, entry.status, entry.resolution])).toEqual(
      [["sug", "read", "none"]],
    ),
  );
  expect(result.current.unreadCount).toBe(0);
});

it("shows a pending update to every instance, so the sidebar badge agrees with the Inbox", async () => {
  const { result } = renderHook(
    () => ({ inbox: useProactiveInbox(true), sidebar: useProactiveInbox(true, ["unread"]) }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.sidebar.unreadCount).toBe(1));
  const patch = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion).mockReturnValueOnce(patch.promise);

  act(() => void result.current.inbox.update("sug", { resolution: "not_now" }));
  expect(result.current.sidebar.unreadCount).toBe(0);
  expect(result.current.sidebar.items).toEqual([]);
  await waitFor(() => expect(updateSuggestion).toHaveBeenCalledOnce());

  // A poll that read the item before the dismissal lands on the sidebar's query.
  vi.mocked(listSuggestions).mockResolvedValueOnce(page([item], 1));
  await act(async () => void (await result.current.sidebar.refetch()));
  expect(result.current.sidebar.unreadCount).toBe(0);
  expect(result.current.sidebar.items).toEqual([]);
  expect(result.current.inbox.unreadCount).toBe(0);

  vi.mocked(listSuggestions).mockResolvedValue(page([], 0));
  await act(async () =>
    patch.resolve(saved({ ...item, status: "dismissed", resolution: "not_now" })),
  );
  await waitFor(() => expect(result.current.sidebar.unreadCount).toBe(0));
  expect(result.current.inbox.items).toEqual([]);
});

it("subtracts a dismissal from the unread total once, in every instance, across polls", async () => {
  // Three unread suggestions; one unread fixture would hide a second
  // decrement behind the zero clamp.
  const others = [
    { ...item, id: "two", createdAt: 2 },
    { ...item, id: "three", createdAt: 3 },
  ];
  vi.mocked(listSuggestions).mockResolvedValue(page([...others, item], 3));
  const { result } = renderHook(
    () => ({ inbox: useProactiveInbox(true), sidebar: useProactiveInbox(true, ["unread"]) }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.sidebar.unreadCount).toBe(3));
  const patch = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion).mockReturnValueOnce(patch.promise);

  act(() => void result.current.inbox.update("sug", { resolution: "not_now" }));
  expect(result.current.inbox.unreadCount).toBe(2);
  expect(result.current.sidebar.unreadCount).toBe(2);
  expect(result.current.inbox.items).toEqual(others);
  await waitFor(() => expect(updateSuggestion).toHaveBeenCalledOnce());

  // A poll that read the list before the dismissal lands on both queries.
  await act(async () => void (await result.current.inbox.refetch()));
  await act(async () => void (await result.current.sidebar.refetch()));
  expect(result.current.inbox.unreadCount).toBe(2);
  expect(result.current.sidebar.unreadCount).toBe(2);

  vi.mocked(listSuggestions).mockResolvedValue(page(others, 2));
  await act(async () =>
    patch.resolve(saved({ ...item, status: "dismissed", resolution: "not_now" }, 2)),
  );
  await waitFor(() => expect(result.current.inbox.unreadCount).toBe(2));
  expect(result.current.sidebar.unreadCount).toBe(2);
  expect(result.current.inbox.items).toEqual(others);
});

it("does not subtract again when a poll already reflects the committed change, and keeps the server's total if the final refetch fails", async () => {
  const others = [
    { ...item, id: "two", createdAt: 2 },
    { ...item, id: "three", createdAt: 3 },
  ];
  vi.mocked(listSuggestions).mockResolvedValue(page([...others, item], 3));
  const { result } = renderHook(
    () => ({ inbox: useProactiveInbox(true), sidebar: useProactiveInbox(true, ["unread"]) }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.inbox.unreadCount).toBe(3));
  const patch = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion).mockReturnValueOnce(patch.promise);

  act(() => void result.current.inbox.update("sug", { resolution: "not_now" }));
  expect(result.current.inbox.unreadCount).toBe(2);
  await waitFor(() => expect(updateSuggestion).toHaveBeenCalledOnce());

  // The server committed the dismissal; a poll sees two remaining before the
  // PATCH response arrives. Both lists must still show two, not one.
  vi.mocked(listSuggestions).mockResolvedValue(page(others, 2));
  await act(async () => void (await result.current.inbox.refetch()));
  await act(async () => void (await result.current.sidebar.refetch()));
  expect(result.current.inbox.unreadCount).toBe(2);
  expect(result.current.sidebar.unreadCount).toBe(2);
  expect(result.current.inbox.items).toEqual(others);

  // The response lands, and the refetch it triggers fails: the server's total stays.
  vi.mocked(listSuggestions).mockRejectedValue(new Error("offline"));
  await act(async () =>
    patch.resolve(saved({ ...item, status: "dismissed", resolution: "not_now" }, 2)),
  );
  await waitFor(() => expect(listSuggestions).toHaveBeenCalledTimes(6));
  expect(result.current.inbox.unreadCount).toBe(2);
  expect(result.current.sidebar.unreadCount).toBe(2);
  expect(result.current.inbox.items).toEqual(others);
});

it("settles a list first loaded before the server committed the dismissal on the server's total", async () => {
  // The Unread tab's page stops before the dismissed item, and the server has
  // not applied the dismissal yet: the page counts three. The total stays at
  // three only until the PATCH settles with the server's count.
  const others = [
    { ...item, id: "two", createdAt: 2 },
    { ...item, id: "three", createdAt: 3 },
  ];
  vi.mocked(listSuggestions).mockResolvedValue(page([...others, item], 3));
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.unreadCount).toBe(3));
  const patch = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion).mockReturnValueOnce(patch.promise);
  act(() => void result.current.update("sug", { resolution: "not_now" }));
  expect(result.current.unreadCount).toBe(2);

  vi.mocked(listSuggestions).mockResolvedValue({ ...page(others, 3), nextCursor: "2:two" });
  const unread = renderHook(() => useProactiveInbox(true, ["unread"]), { wrapper });
  await waitFor(() => expect(unread.result.current.items).toEqual(others));
  expect(unread.result.current.unreadCount).toBe(3);

  // The server commits; its reply carries the total, and so does any refetch.
  vi.mocked(listSuggestions).mockResolvedValue({ ...page(others, 2), nextCursor: "2:two" });
  await act(async () =>
    patch.resolve(saved({ ...item, status: "dismissed", resolution: "not_now" }, 2)),
  );
  expect(unread.result.current.unreadCount).toBe(2);
  expect(result.current.unreadCount).toBe(2);
});

it("sends updates to different suggestions one at a time, so an older total cannot overwrite a newer one", async () => {
  const a = { ...item, id: "a", createdAt: 3 };
  const b = { ...item, id: "b", createdAt: 2 };
  const c = { ...item, id: "c", createdAt: 1 };
  vi.mocked(listSuggestions).mockResolvedValue(page([a, b, c], 3));
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.unreadCount).toBe(3));
  const patchA = deferred<SuggestionUpdateResult>();
  const patchB = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion)
    .mockReturnValueOnce(patchA.promise)
    .mockReturnValueOnce(patchB.promise);

  act(() => void result.current.update("a", { resolution: "not_now" }));
  act(() => void result.current.update("b", { resolution: "not_now" }));
  expect(result.current.items).toEqual([c]);
  expect(result.current.unreadCount).toBe(1);
  // B's PATCH waits for A's reply, so the server's totals arrive in order.
  await waitFor(() => expect(updateSuggestion).toHaveBeenCalledTimes(1));
  await act(async () => {});
  expect(updateSuggestion).toHaveBeenCalledTimes(1);

  await act(async () =>
    patchA.resolve(saved({ ...a, status: "dismissed", resolution: "not_now" }, 2)),
  );
  await waitFor(() => expect(updateSuggestion).toHaveBeenCalledTimes(2));
  // A's reply says two unread; B's pending dismissal still shows one.
  expect(result.current.unreadCount).toBe(1);

  vi.mocked(listSuggestions).mockRejectedValue(new Error("offline"));
  await act(async () =>
    patchB.resolve(saved({ ...b, status: "dismissed", resolution: "not_now" }, 1)),
  );
  await waitFor(() => expect(listSuggestions).toHaveBeenCalledTimes(2));
  expect(result.current.items).toEqual([c]);
  expect(result.current.unreadCount).toBe(1);
});

it("trusts the total of a list first loaded while the dismissal is in flight", async () => {
  const others = [
    { ...item, id: "two", createdAt: 2 },
    { ...item, id: "three", createdAt: 3 },
  ];
  vi.mocked(listSuggestions).mockResolvedValue(page([...others, item], 3));
  const { result } = renderHook(() => useProactiveInbox(true), { wrapper });
  await waitFor(() => expect(result.current.unreadCount).toBe(3));
  const patch = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion).mockReturnValueOnce(patch.promise);
  act(() => void result.current.update("sug", { resolution: "not_now" }));
  expect(result.current.unreadCount).toBe(2);

  // The Unread tab opens now; the server has applied the dismissal, so its
  // first page lacks the item and already counts two.
  vi.mocked(listSuggestions).mockResolvedValue(page(others, 2));
  const unread = renderHook(() => useProactiveInbox(true, ["unread"]), { wrapper });
  await waitFor(() => expect(unread.result.current.items).toEqual(others));
  expect(unread.result.current.unreadCount).toBe(2);
  expect(result.current.unreadCount).toBe(2);

  await act(async () =>
    patch.resolve(saved({ ...item, status: "dismissed", resolution: "not_now" }, 2)),
  );
  expect(unread.result.current.unreadCount).toBe(2);
  expect(result.current.unreadCount).toBe(2);
});

it.each(["succeeds", "fails"])(
  "moves a list's unread total even when its loaded pages stop before the item, and the PATCH %s",
  async (outcome) => {
    // The All tab's first page holds a newer read item; the older unread one is
    // behind it. The Unread tab's page holds the unread one.
    const newer: Suggestion = { ...item, id: "newer", status: "read", createdAt: 2 };
    vi.mocked(listSuggestions).mockImplementation(async (_cursor, statuses) =>
      statuses?.length === 1 ? page([item], 1) : { ...page([newer], 1), nextCursor: "1:sug" },
    );
    const { result } = renderHook(
      () => ({ all: useProactiveInbox(true), unread: useProactiveInbox(true, ["unread"]) }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.unread.items).toEqual([item]));
    await waitFor(() => expect(result.current.all.unreadCount).toBe(1));
    const patch = deferred<SuggestionUpdateResult>();
    vi.mocked(updateSuggestion).mockReturnValueOnce(patch.promise);

    // Expanding the item on the Unread tab marks it read.
    act(() => void result.current.unread.update("sug", { status: "read" }));
    expect(result.current.unread.unreadCount).toBe(0);
    expect(result.current.all.unreadCount).toBe(0);

    vi.mocked(listSuggestions).mockImplementation(() => new Promise(() => {}));
    if (outcome === "succeeds") {
      await act(async () => patch.resolve(saved({ ...item, status: "read" })));
      expect(result.current.all.unreadCount).toBe(0);
      expect(result.current.unread.unreadCount).toBe(0);
    } else {
      await act(async () => patch.reject(new Error("offline")));
      await waitFor(() => expect(showToast).toHaveBeenCalledOnce());
      // Both lists go back to one unread item, the one that never loaded included.
      expect(result.current.all.unreadCount).toBe(1);
      expect(result.current.unread.unreadCount).toBe(1);
      expect(result.current.unread.items).toEqual([item]);
    }
  },
);

it("keeps a queued item's unread move on a list that never loaded it after another item's PATCH succeeds", async () => {
  // The All tab's first page holds a newer read item; both unread ones are
  // behind it. The Unread tab's page holds both.
  const first: Suggestion = { ...item, id: "first", createdAt: 1 };
  const second: Suggestion = { ...item, id: "second", createdAt: 0 };
  const newer: Suggestion = { ...item, id: "newer", status: "read", createdAt: 2 };
  vi.mocked(listSuggestions).mockImplementation(async (_cursor, statuses) =>
    statuses?.length === 1
      ? page([first, second], 2)
      : { ...page([newer], 2), nextCursor: "1:first" },
  );
  const { result } = renderHook(
    () => ({ all: useProactiveInbox(true), unread: useProactiveInbox(true, ["unread"]) }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.unread.items).toEqual([first, second]));
  await waitFor(() => expect(result.current.all.unreadCount).toBe(2));
  const patchFirst = deferred<SuggestionUpdateResult>();
  const patchSecond = deferred<SuggestionUpdateResult>();
  vi.mocked(updateSuggestion)
    .mockReturnValueOnce(patchFirst.promise)
    .mockReturnValueOnce(patchSecond.promise);

  // Both are expanded before the first read mark is saved.
  act(() => void result.current.unread.update("first", { status: "read" }));
  act(() => void result.current.unread.update("second", { status: "read" }));
  expect(result.current.all.unreadCount).toBe(0);
  expect(result.current.unread.unreadCount).toBe(0);

  vi.mocked(listSuggestions).mockImplementation(() => new Promise(() => {}));
  // The first reply counts one unread item: the second mark is not saved yet.
  await act(async () => patchFirst.resolve(saved({ ...first, status: "read" }, 1)));
  expect(result.current.all.unreadCount).toBe(0);
  expect(result.current.unread.unreadCount).toBe(0);

  await act(async () => patchSecond.resolve(saved({ ...second, status: "read" }, 0)));
  expect(result.current.all.unreadCount).toBe(0);
  expect(result.current.unread.unreadCount).toBe(0);
});
