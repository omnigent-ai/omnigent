import { QueryClient, QueryClientProvider, focusManager } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setOmnigentHostConfig } from "@/lib/host";
import { readSavedSessionList } from "@/lib/savedSessionList";
import {
  clearRecentlyCreated,
  insertCreatedRowIntoCaches,
  overlayArchivedIntoCaches,
  PINNED_LABEL_KEY,
} from "@/lib/sessionListCache";
import { ApiError } from "@/lib/sessionsApi";
import { sessionRowsPage, type ScopeCacheData } from "@/lib/sidebarData";
import {
  noteRateLimited,
  resetRateLimitWindowForTests,
  runRateLimitRecoveries,
} from "@/lib/throttleWindow";
import {
  clearSessionTombstones,
  fetchConversationsPage,
  useRenameConversation,
  useStopAndDeleteConversation,
  useTogglePinnedConversation,
  type Conversation,
  type ConversationsPage,
} from "./useConversations";
import { useScopeCache } from "./useScopeCache";
import type * as ConversationsModule from "./useConversations";
import type * as IdentityModule from "@/lib/identity";
import { seedSavedSessionList } from "@/test/savedSessionListSeed";
import { wireListRow } from "@/test/sessionListWire";

vi.mock("./useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof ConversationsModule>()),
  fetchConversationsPage: vi.fn(),
}));
const identity = vi.hoisted(() => ({
  viewerId: "alice" as string | null,
  resolution: Promise.resolve<string | null>("alice"),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => identity.viewerId,
  resolveIdentity: () => identity.resolution,
}));
const recovery = vi.hoisted(() => ({ handedOver: [] as unknown[], withdrawn: 0 }));
vi.mock("@/lib/transientReadRecovery", () => ({
  recoverTransientRead: (error: unknown) => {
    recovery.handedOver.push(error);
    return () => {
      recovery.withdrawn += 1;
    };
  },
}));
const fetchPage = vi.mocked(fetchConversationsPage);
const key = ["conversations", "", false, null, "mine"];
const rows = (start: number, count: number, shared = false): Conversation[] =>
  Array.from({ length: count }, (_, i) =>
    wireListRow(`s${start + i}`, {
      updated_at: 10000 - start - i,
      created_at: 1,
      title: `Session ${start + i}`,
      owner: shared ? "bob" : "alice",
      permission_level: shared ? 1 : 4,
    }),
  );
let client: QueryClient;
beforeEach(() => {
  localStorage.clear();
  identity.viewerId = "alice";
  identity.resolution = Promise.resolve("alice");
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0, gcTime: Infinity } },
  });
  fetchPage
    .mockReset()
    .mockImplementation(async ({ after, limit = 30, visibility }) =>
      sessionRowsPage(
        rows(after ? Number(after.slice(1)) + 1 : 1, limit, visibility === "shared"),
        true,
      ),
    );
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  focusManager.setFocused(undefined);
  setOmnigentHostConfig({});
  clearSessionTombstones();
  clearRecentlyCreated();
  resetRateLimitWindowForTests();
});
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
const cached = () => client.getQueryData<ScopeCacheData>(key)!;

it.each(["mine", "shared"] as const)(
  "refreshes the complete loaded %s window in one request",
  async (scope) => {
    const { result } = renderHook(() => useScopeCache(scope, 60_000), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    await act(async () => {
      await result.current.fetchNextPage();
    });
    const replacement = rows(2, 60, scope === "shared").map((row) => ({
      ...row,
      title: "Refreshed",
    }));
    fetchPage.mockClear().mockResolvedValueOnce(sessionRowsPage(replacement, true));
    await act(async () => {
      await result.current.refetch();
    });
    await waitFor(() => expect(result.current.data?.pages[0].data).toEqual(replacement));
    expect(fetchPage).toHaveBeenCalledTimes(1);
    expect(fetchPage.mock.calls[0][0]).toMatchObject({ limit: 60, visibility: scope });
    expect(fetchPage.mock.calls[0][0].after).toBeUndefined();
    await act(async () => {
      await result.current.fetchNextPage();
    });
    expect(fetchPage.mock.calls[1][0].after).toBe("s61");
  },
);

it("caps refresh at 100 while retaining older history and refreshing the entire prefix", async () => {
  const { result } = renderHook(() => useScopeCache("mine", 60_000), { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  // Each page needs the cursor returned by its predecessor.
  for (let i = 0; i < 7; i++) {
    // oxlint-disable-next-line no-await-in-loop
    await act(async () => {
      await result.current.fetchNextPage();
    });
  }
  expect(cached().pages[0].data).toHaveLength(240);
  const replacement = [{ ...rows(1, 1)[0], id: "new", updated_at: 20000 }, ...rows(2, 99)];
  fetchPage.mockClear().mockResolvedValueOnce(sessionRowsPage(replacement, true));
  await act(async () => {
    await result.current.refetch();
  });
  expect(fetchPage.mock.calls[0][0].limit).toBe(100);
  expect(cached().pages[0].data.map((row) => row.id)).toEqual(
    [...replacement, ...rows(101, 140)].map((row) => row.id),
  );
  expect(cached().pages[0].last_id).toBe("s240");
});

it.each([null, 4])(
  "filters mixed scopes with permission level %s, retaining cursor and window size",
  async (permission_level) => {
    fetchPage.mockResolvedValue(
      sessionRowsPage(
        [
          ...rows(1, 1).map((row) => ({ ...row, permission_level })),
          ...rows(2, 1, true).map((row) => ({ ...row, permission_level })),
        ],
        true,
      ),
    );
    const { result } = renderHook(
      () => ({ mine: useScopeCache("mine", 60_000), shared: useScopeCache("shared", 180_000) }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
    expect(result.current.mine.data?.pages[0].data.map((row) => row.id)).toEqual(["s1"]);
    expect(result.current.shared.data?.pages[0].data.map((row) => row.id)).toEqual(["s2"]);
    expect(result.current.mine.data?.pages[0].last_id).toBe("s2");
    await act(async () => {
      await result.current.mine.fetchNextPage();
    });
    await act(async () => {
      await result.current.mine.refetch();
    });
    expect(fetchPage.mock.calls.at(-1)?.[0].limit).toBe(60);
  },
);

it("keeps polling, focus and invalidation to one request after loading more rows", async () => {
  vi.useFakeTimers();
  const { result } = renderHook(() => useScopeCache("mine", 60_000), { wrapper });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10);
  });
  await act(async () => {
    await result.current.fetchNextPage();
  });
  fetchPage.mockClear();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60_000);
  });
  await act(async () => {
    await client.invalidateQueries({ queryKey: key });
  });
  client.setQueryData(key, cached(), { updatedAt: Date.now() - 40_000 });
  await act(async () => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(fetchPage).toHaveBeenCalledTimes(3);
  expect(
    fetchPage.mock.calls.every(([args]) => args.after === undefined && args.limit === 60),
  ).toBe(true);
});

it("waits for pagination before refreshing the expanded window", async () => {
  const { result } = renderHook(() => useScopeCache("mine", 60_000), { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  let finish!: (page: ConversationsPage) => void;
  fetchPage.mockClear().mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  let next!: Promise<unknown>;
  act(() => {
    next = result.current.fetchNextPage();
  });
  await waitFor(() => expect(finish).toBeDefined());
  let refresh!: Promise<unknown>;
  act(() => {
    refresh = result.current.refetch();
  });
  expect(fetchPage).toHaveBeenCalledTimes(1);
  await act(async () => {
    finish(sessionRowsPage(rows(31, 30), true));
    await next;
    await refresh;
  });
  expect(fetchPage.mock.calls[1][0].limit).toBe(60);
  expect(cached().pages[0].data).toHaveLength(60);
});

it("deduplicates load-more clicks and discards a pending page when disabled", async () => {
  let enabled = true;
  const { result, rerender } = renderHook(() => useScopeCache("mine", 60_000, enabled), {
    wrapper,
  });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  let finish!: (page: ConversationsPage) => void;
  fetchPage.mockClear().mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  let next!: Promise<unknown>;
  act(() => {
    next = result.current.fetchNextPage();
    void result.current.fetchNextPage();
  });
  await waitFor(() => expect(fetchPage).toHaveBeenCalledTimes(1));
  enabled = false;
  rerender();
  expect(fetchPage.mock.calls[0][0].signal?.aborted).toBe(true);
  await act(async () => {
    finish(sessionRowsPage(rows(31, 30), true));
    await next;
  });
  expect(cached().pages[0].data).toHaveLength(30);
});

it.each(["mine", "shared"] as const)(
  "queues one %s page behind refresh and uses the refreshed cursor",
  async (scope) => {
    const { result } = renderHook(() => ({ ...useScopeCache(scope, 60_000) }), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    let finish!: (page: ConversationsPage) => void;
    fetchPage.mockClear().mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    let refresh!: Promise<unknown>;
    act(() => {
      refresh = result.current.refetch();
    });
    await waitFor(() => expect(finish).toBeDefined());
    expect(result.current.isFetchingNextPage).toBe(false);
    let next!: Promise<unknown>;
    act(() => {
      next = result.current.fetchNextPage();
      void result.current.fetchNextPage();
    });
    await waitFor(() => expect(result.current.isFetchingNextPage).toBe(true));
    expect(fetchPage).toHaveBeenCalledTimes(1);
    const replacement = rows(2, 30, scope === "shared");
    await act(async () => {
      finish(sessionRowsPage(replacement, true));
      await refresh;
      await next;
    });
    expect(fetchPage).toHaveBeenCalledTimes(2);
    expect(fetchPage.mock.calls[1][0]).toMatchObject({ after: "s31", visibility: scope });
    await waitFor(() =>
      expect(result.current.data?.pages[0].data).toEqual([
        ...replacement,
        ...rows(32, 30, scope === "shared"),
      ]),
    );
  },
);

it.each(["disabled", "exhausted", "failed", "replaced"])(
  "handles a %s refresh while load more is queued",
  async (scenario) => {
    let enabled = true;
    const { result, rerender } = renderHook(() => ({ ...useScopeCache("mine", 60_000, enabled) }), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    let finish!: (page: ConversationsPage) => void;
    let fail!: (error: Error) => void;
    fetchPage.mockClear().mockImplementationOnce(
      () =>
        new Promise((resolve, reject) => {
          finish = resolve;
          fail = reject;
        }),
    );
    let refresh!: Promise<unknown>;
    let next!: Promise<unknown>;
    act(() => {
      refresh = result.current.refetch();
    });
    await waitFor(() => expect(finish).toBeDefined());
    act(() => {
      next = result.current.fetchNextPage();
    });
    await waitFor(() => expect(result.current.isFetchingNextPage).toBe(true));
    if (scenario === "disabled") {
      enabled = false;
      rerender();
    }
    await act(async () => {
      if (scenario === "replaced") await result.current.refetch();
      if (scenario === "failed") fail(new ApiError("Bad request", 400, null));
      else finish(sessionRowsPage(rows(2, 30), scenario !== "exhausted"));
      await refresh;
      await next;
    });
    const shouldAppend = scenario === "failed" || scenario === "replaced";
    expect(fetchPage).toHaveBeenCalledTimes(scenario === "replaced" ? 3 : shouldAppend ? 2 : 1);
    expect(cached().pages[0].data).toHaveLength(shouldAppend ? 60 : 30);
    if (shouldAppend) expect(fetchPage.mock.calls.at(-1)?.[0].after).toBe("s30");
  },
);

it("preserves loaded rows after a failed refresh and recovers on retry", async () => {
  const { result } = renderHook(() => useScopeCache("mine", 60_000), { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  await act(async () => {
    await result.current.fetchNextPage();
  });
  fetchPage.mockRejectedValueOnce(new ApiError("Bad request", 400, null));
  await act(async () => {
    await result.current.refetch();
  });
  await waitFor(() => expect(result.current.isError).toBe(true));
  expect(cached().pages[0].data).toHaveLength(60);
  await act(async () => {
    await result.current.refetch();
  });
  await waitFor(() => expect(result.current.isError).toBe(false));
});

it("retries a transient refresh failure but not a client error", async () => {
  const { result } = renderHook(() => useScopeCache("mine", 60_000), { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));

  fetchPage.mockClear().mockRejectedValueOnce(new Error("offline"));
  await act(async () => {
    await result.current.refetch();
  });
  await waitFor(() => expect(result.current.isFetching).toBe(false));
  expect(fetchPage).toHaveBeenCalledTimes(2);
  expect(result.current.isError).toBe(false);

  fetchPage.mockClear().mockRejectedValueOnce(new ApiError("Forbidden", 403, null));
  await act(async () => {
    await result.current.refetch();
  });
  await waitFor(() => expect(result.current.isError).toBe(true));
  expect(fetchPage).toHaveBeenCalledTimes(1);
});

describe("a next page refused with 429", () => {
  // The page's response observer counts each refusal before the read fails.
  const refuse = async (): Promise<never> => {
    noteRateLimited(1_000);
    throw new ApiError("Too Many Requests", 429, null, 1_000);
  };

  it("is fetched again by the page's rate-limit recovery once the limit lifts", async () => {
    const { result } = renderHook(() => useScopeCache("mine", 60_000), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    fetchPage.mockImplementationOnce(refuse);
    await act(async () => {
      await result.current.fetchNextPage().catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));

    // Still refused: the recovery says so, and the page stays failed.
    fetchPage.mockImplementationOnce(refuse);
    await act(async () => {
      expect(await runRateLimitRecoveries()).toBe(true);
    });
    expect(result.current.isError).toBe(true);

    await act(async () => {
      expect(await runRateLimitRecoveries()).toBe(false);
    });
    await waitFor(() => expect(result.current.isError).toBe(false));
    expect(cached().pages.flatMap((page) => page.data)).toHaveLength(60);
    // Recovered: nothing is left for a later pass.
    fetchPage.mockClear();
    await act(async () => {
      expect(await runRateLimitRecoveries()).toBe(false);
    });
    expect(fetchPage).not.toHaveBeenCalled();
  });

  it("isn't retried by the recovery when it failed for another reason", async () => {
    const { result } = renderHook(() => useScopeCache("mine", 60_000), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    fetchPage.mockRejectedValueOnce(new ApiError("Server error", 500, null));
    await act(async () => {
      await result.current.fetchNextPage().catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    fetchPage.mockClear();
    await act(async () => {
      expect(await runRateLimitRecoveries()).toBe(false);
    });
    expect(fetchPage).not.toHaveBeenCalled();
  });
});

describe("a next page that failed on a 502", () => {
  beforeEach(() => {
    recovery.handedOver = [];
    recovery.withdrawn = 0;
  });

  it("is handed to the transient-read recovery, and withdrawn when the order changes", async () => {
    const { result, rerender } = renderHook(
      ({ sortBy }: { sortBy: "updated_at" | "created_at" }) =>
        useScopeCache("mine", 60_000, true, undefined, null, undefined, sortBy),
      { wrapper, initialProps: { sortBy: "updated_at" } },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const badGateway = new ApiError("Bad Gateway", 502, null);
    fetchPage.mockRejectedValueOnce(badGateway);
    await act(async () => {
      await result.current.fetchNextPage().catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(recovery.handedOver).toEqual([badGateway]);

    // The failed page was for the old order: it's dropped, not re-read for the new list.
    rerender({ sortBy: "created_at" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.isError).toBe(false);
    expect(recovery.withdrawn).toBe(1);
    expect(recovery.handedOver).toHaveLength(1);
  });
});

it("recovers a stale pagination cursor by restarting the window", async () => {
  const { result } = renderHook(() => useScopeCache("mine", 60_000), { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  fetchPage.mockRejectedValueOnce(new ApiError("Cursor deleted", 400, "stale_cursor"));
  await act(async () => {
    await result.current.fetchNextPage().catch(() => {});
  });
  await waitFor(() => expect(result.current.isError).toBe(false));
  expect(fetchPage.mock.calls.at(-1)?.[0].limit).toBe(30);
});

it("honors configured refresh timing and a smaller refresh cap", async () => {
  vi.useFakeTimers();
  const { result } = renderHook(() => useScopeCache("mine", 20_000, true, 45), { wrapper });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10);
  });
  await act(async () => {
    await result.current.fetchNextPage();
  });
  fetchPage.mockClear();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(20_000);
  });
  expect(fetchPage).toHaveBeenCalledTimes(1);
  expect(fetchPage.mock.calls[0][0].limit).toBe(45);
  expect(cached().pages[0].data).toHaveLength(60);
});

it("rechecks ownership automatically when identity resolves after the lists", async () => {
  identity.viewerId = null;
  let resolve!: (id: string) => void;
  identity.resolution = new Promise((finish) => {
    resolve = finish;
  });
  fetchPage.mockResolvedValue(
    sessionRowsPage(
      [...rows(1, 1), ...rows(2, 1, true)].map((row) => ({ ...row, permission_level: 4 })),
    ),
  );
  const { result } = renderHook(
    () => ({ mine: useScopeCache("mine", false), shared: useScopeCache("shared", false) }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
  expect(result.current.shared.data?.pages[0].data).toEqual([]);
  await act(async () => {
    identity.viewerId = "alice";
    resolve("alice");
    await identity.resolution;
  });
  await waitFor(() =>
    expect(result.current.mine.data?.pages[0].data.map((row) => row.id)).toEqual(["s1"]),
  );
  expect(result.current.shared.data?.pages[0].data.map((row) => row.id)).toEqual(["s2"]);
  expect(fetchPage).toHaveBeenCalledTimes(2);
});

it.each(["mine", "shared"] as const)(
  "uses configured page sizes and refresh growth for %s",
  async (scope) => {
    const { result, rerender } = renderHook(
      ({ size, cap }) => useScopeCache(scope, false, true, cap, null, size),
      { wrapper, initialProps: { size: 50, cap: 75 } },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchPage.mock.calls[0][0].limit).toBe(50);
    await act(async () => {
      await result.current.fetchNextPage();
    });
    expect(fetchPage.mock.calls[1][0]).toMatchObject({ limit: 50, after: "s50" });
    await waitFor(() => expect(result.current.data?.windowSize).toBe(100));
    await act(async () => {
      await result.current.refetch();
    });
    expect(fetchPage.mock.calls[2][0].limit).toBe(75);
    expect(result.current.data?.pages[0].data).toHaveLength(100);
    rerender({ size: 25, cap: 90 });
    await act(async () => {
      await result.current.fetchNextPage();
    });
    expect(fetchPage.mock.calls[3][0]).toMatchObject({ limit: 25, after: "s100" });
    await waitFor(() => expect(result.current.data?.windowSize).toBe(125));
    await act(async () => {
      await result.current.refetch();
    });
    expect(fetchPage.mock.calls[4][0].limit).toBe(90);
    await waitFor(() => expect(result.current.data?.pages[0].data).toHaveLength(125));
  },
);

it("applies the refresh cap only after the initial configured page", async () => {
  const { result } = renderHook(() => useScopeCache("mine", false, true, 20, null, 50), {
    wrapper,
  });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(fetchPage.mock.calls[0][0].limit).toBe(50);
  await act(async () => {
    await result.current.refetch();
  });
  expect(fetchPage.mock.calls[1][0].limit).toBe(20);
  expect(result.current.data?.windowSize).toBe(50);
});

describe("the saved session list", () => {
  const savedRow: Conversation = { ...rows(900, 1)[0], title: "Saved" };
  const pageHidden = () => window.dispatchEvent(new Event("pagehide"));
  const saved = () => readSavedSessionList("alice") ?? [];
  const titles = (list: Conversation[] | undefined) => list?.map((row) => row.title);
  const shown = (data: ScopeCacheData | undefined) => titles(data?.pages.flatMap((p) => p.data));

  it("isn't shown during a normal load", async () => {
    seedSavedSessionList("alice", [savedRow]);
    let finish!: (page: ConversationsPage) => void;
    fetchPage.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const { result } = renderHook(() => useScopeCache("mine", false), { wrapper });
    await waitFor(() => expect(finish).toBeDefined());
    expect(result.current.data).toBeUndefined();
    expect(result.current.savedData).toBeUndefined();
    await act(async () => finish(sessionRowsPage(rows(1, 2))));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(shown(result.current.data)).toEqual(["Session 1", "Session 2"]);
    expect(result.current.savedData).toBeUndefined();
  });

  it("stands in as soon as an attempt fails, while the retry runs", async () => {
    seedSavedSessionList("alice", [savedRow]);
    fetchPage
      .mockRejectedValueOnce(new Error("offline"))
      .mockImplementationOnce(() => new Promise(() => {}));
    const { result } = renderHook(() => useScopeCache("mine", false), { wrapper });
    await waitFor(() => expect(shown(result.current.savedData)).toEqual(["Saved"]));
    expect(result.current.data).toBeUndefined();
    expect(result.current.isLoading).toBe(true);
    expect(result.current.isError).toBe(false);
  });

  it("keeps the failed query's state, and gives way when a retry succeeds", async () => {
    seedSavedSessionList("alice", [savedRow]);
    fetchPage.mockRejectedValue(new ApiError("Unavailable", 503, null));
    const { result } = renderHook(() => useScopeCache("mine", false), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(shown(result.current.savedData)).toEqual(["Saved"]);
    // `data` stays the fetched list, so readers that act on it wait for a fetch.
    expect(result.current.data).toBeUndefined();
    expect(result.current.hasNextPage).toBe(false);
    // The query itself never holds the saved rows.
    expect(client.getQueryState(key)).toMatchObject({ status: "error", data: undefined });
    pageHidden();
    expect(titles(saved())).toEqual(["Saved"]);

    let finish!: (page: ConversationsPage) => void;
    fetchPage.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    act(() => void result.current.refetch());
    await waitFor(() => expect(finish).toBeDefined());
    expect(shown(result.current.savedData)).toEqual(["Saved"]);
    await act(async () => finish(sessionRowsPage(rows(1, 1))));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(shown(result.current.data)).toEqual(["Session 1"]);
    expect(result.current.savedData).toBeUndefined();
    pageHidden();
    expect(titles(saved())).toEqual(["Session 1"]);
  });

  it("saves each successful fetch, and only the viewer's own list", async () => {
    const { result } = renderHook(
      () => ({ mine: useScopeCache("mine", false), shared: useScopeCache("shared", false) }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
    await waitFor(() => expect(result.current.mine.isSuccess).toBe(true));
    pageHidden();
    expect(saved().map((row) => row.id)).toEqual(rows(1, 30).map((row) => row.id));
    expect(localStorage.length).toBe(1);
  });

  it.each<[string, () => void, (list: Conversation[]) => void]>([
    [
      "a created session",
      () =>
        insertCreatedRowIntoCaches(client, {
          ...rows(1, 1)[0],
          id: "new",
          title: "New",
          updated_at: 20_000,
        }),
      (list) => expect(list.slice(0, 2).map((row) => row.id)).toEqual(["new", "s1"]),
    ],
    [
      "an archive",
      () => overlayArchivedIntoCaches(client, "s1", true),
      (list) => expect(list.map((row) => row.id)).not.toContain("s1"),
    ],
  ])("saves %s", async (_change, change, check) => {
    const { result } = renderHook(() => useScopeCache("mine", false), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    act(change);
    pageHidden();
    check(saved());
  });

  it("follows an optimistic rename and its rollback", async () => {
    let respond!: (response: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            respond = resolve;
          }),
      ),
    );
    const { result } = renderHook(
      () => ({ list: useScopeCache("mine", false), rename: useRenameConversation() }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    act(() => result.current.rename.mutate({ id: "s1", title: "Renamed" }));
    await waitFor(() => expect(respond).toBeDefined());
    pageHidden();
    expect(saved()[0].title).toBe("Renamed");
    await act(async () => respond(new Response("{}", { status: 500 })));
    await waitFor(() => expect(result.current.rename.isError).toBe(true));
    pageHidden();
    expect(saved()[0].title).toBe("Session 1");
  });

  it("follows a delete", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(null, { status: 204 })),
    );
    const { result } = renderHook(
      () => ({ list: useScopeCache("mine", false), remove: useStopAndDeleteConversation() }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    await act(async () => {
      await result.current.remove.mutateAsync({ id: "s1" });
    });
    pageHidden();
    expect(saved().map((row) => row.id)).not.toContain("s1");
    expect(saved()).toHaveLength(29);
  });

  it("follows a pin", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json({ id: "s2", object: "conversation", labels: { [PINNED_LABEL_KEY]: "7" } }),
      ),
    );
    const { result } = renderHook(
      () => ({ list: useScopeCache("mine", false), pin: useTogglePinnedConversation() }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    await act(async () => {
      await result.current.pin.mutateAsync({ id: "s2", pinned: true, pinnedAt: 7 });
    });
    pageHidden();
    expect(saved().find((row) => row.id === "s2")?.labels[PINNED_LABEL_KEY]).toBe("7");
  });

  it("waits for the viewer before saving", async () => {
    identity.viewerId = null;
    let resolve!: (id: string) => void;
    identity.resolution = new Promise((finish) => {
      resolve = finish;
    });
    const { result } = renderHook(() => useScopeCache("mine", false), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    pageHidden();
    expect(localStorage.length).toBe(0);
    await act(async () => {
      identity.viewerId = "alice";
      resolve("alice");
      await identity.resolution;
    });
    pageHidden();
    expect(saved()).toHaveLength(30);
  });

  it("neither shows nor keeps a saved list when the host turns saving off", async () => {
    seedSavedSessionList("alice", [savedRow]);
    setOmnigentHostConfig({ persistSessionList: false });
    fetchPage.mockRejectedValue(new ApiError("Unavailable", 503, null));
    const { result } = renderHook(() => useScopeCache("mine", false), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(result.current.savedData).toBeUndefined();
    expect(localStorage.length).toBe(0);
  });
});
