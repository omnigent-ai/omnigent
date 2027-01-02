// Standing invariants for async work that outlives or outpaces its component:
// session image loads and the session-updates stream's cache reconciles.

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import type { SessionImage as SessionImageComponent } from "@/components/SessionImage";
import { SessionUpdatesProvider } from "@/hooks/SessionUpdatesProvider";
import type { Conversation } from "@/hooks/useConversations";
import type * as HostModule from "@/lib/host";
import type * as IdentityModule from "@/lib/identity";
import { RECONCILE_DEBOUNCE_MS, RECONCILE_MIN_GAP_MS } from "@/lib/listReconcileScheduler";
import type { ConversationsInfiniteData } from "@/lib/sessionListCache";

import {
  createDeferred,
  createInvariantQueryClient,
  describeUnmountSafeAsync,
  type Deferred,
} from "./harness";

const authenticatedFetch = vi.fn<(path: string) => Promise<Response>>();
const hostFetcher = vi.fn<() => (() => void) | undefined>(() => undefined);

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (path: string) => authenticatedFetch(path),
}));
vi.mock("@/lib/host", async (importOriginal) => {
  const actual = await importOriginal<typeof HostModule>();
  return {
    ...actual,
    getOmnigentHostConfig: () => ({ ...actual.getOmnigentHostConfig(), fetcher: hostFetcher() }),
  };
});

type FrameListener = (frame: unknown, discovered?: string[]) => void;

// A stand-in for the updates socket that honors unsubscribe, so leaked listeners show.
const socket = vi.hoisted(() => ({
  frameListeners: new Set<FrameListener>(),
  statusListeners: new Set<() => void>(),
  setWatched: vi.fn(),
  start: vi.fn(),
  stop: vi.fn(),
}));
vi.mock("@/lib/sessionUpdatesSocket", () => ({
  sessionUpdatesSocket: {
    start: socket.start,
    stop: socket.stop,
    refreshRouting: () => {},
    setWatched: socket.setWatched,
    subscribe: (listener: FrameListener) => {
      socket.frameListeners.add(listener);
      return () => socket.frameListeners.delete(listener);
    },
    subscribeStatus: (listener: () => void) => {
      socket.statusListeners.add(listener);
      return () => socket.statusListeners.delete(listener);
    },
    isConnected: () => true,
  },
}));

afterEach(() => {
  cleanup();
  authenticatedFetch.mockReset();
  hostFetcher.mockReset();
  hostFetcher.mockReturnValue(undefined);
});

describe("SessionImage", () => {
  // Images are cached per module instance, so every test loads a fresh one.
  let SessionImage: typeof SessionImageComponent;
  let createObjectURL: ReturnType<typeof vi.fn<() => string>>;
  let revokeObjectURL: ReturnType<typeof vi.fn<(url: string) => void>>;

  beforeEach(async () => {
    vi.resetModules();
    ({ SessionImage } = await import("@/components/SessionImage"));
    let created = 0;
    createObjectURL = vi.fn(() => `blob:invariant/${(created += 1)}`);
    revokeObjectURL = vi.fn();
    // jsdom has neither; define them on the real URL so `new URL` keeps working.
    Object.defineProperty(URL, "createObjectURL", { configurable: true, value: createObjectURL });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: revokeObjectURL });
  });

  afterEach(() => {
    Reflect.deleteProperty(URL, "createObjectURL");
    Reflect.deleteProperty(URL, "revokeObjectURL");
  });

  const imagePath = (name: string) => `/v1/sessions/conv_a/resources/files/${name}/content`;
  const imageBytes = () => new Response("image-bytes", { status: 200 });

  describe("fetched through the host", () => {
    let download: Deferred<Response>;

    beforeEach(() => {
      hostFetcher.mockReturnValue(() => {});
      download = createDeferred<Response>();
      authenticatedFetch.mockReturnValue(download.promise);
    });

    describeUnmountSafeAsync("SessionImage", {
      mount: () => render(<SessionImage path={imagePath("late")} alt="late" />),
      settle: (outcome) => {
        if (outcome === "resolve") download.resolve(imageBytes());
        else download.reject(new Error("network down"));
      },
      verify: async (outcome) => {
        // No URL is revoked behind a later mount's back, and none is minted for a failure.
        expect(revokeObjectURL).not.toHaveBeenCalled();
        expect(createObjectURL).toHaveBeenCalledTimes(outcome === "resolve" ? 1 : 0);

        authenticatedFetch.mockResolvedValue(imageBytes());
        render(<SessionImage path={imagePath("late")} alt="late" />);
        expect(await screen.findByRole("img", { name: "late" })).toHaveAttribute(
          "src",
          "blob:invariant/1",
        );
        // The finished download is reused; the failed one is asked for again.
        expect(authenticatedFetch).toHaveBeenCalledTimes(outcome === "resolve" ? 1 : 2);
        expect(createObjectURL).toHaveBeenCalledTimes(1);
      },
    });

    it("revokes each object URL it stops holding, and holds a bounded number", async () => {
      authenticatedFetch.mockImplementation(async () => imageBytes());
      const names = Array.from({ length: 40 }, (_, index) => `image_${index}`);

      render(
        <>
          {names.map((name) => (
            <SessionImage key={name} path={imagePath(name)} alt={name} />
          ))}
        </>,
      );
      await waitFor(() => expect(screen.getAllByRole("img")).toHaveLength(names.length));

      expect(createObjectURL).toHaveBeenCalledTimes(40);
      const revoked = revokeObjectURL.mock.calls.map(([url]) => url);
      // Each URL goes back at most once, and what stays held is capped.
      expect(new Set(revoked).size).toBe(revoked.length);
      expect(40 - revoked.length).toBeLessThanOrEqual(32);
      expect(revoked.length).toBeGreaterThan(0);
    });
  });

  it("stops reloading an image that keeps failing after a bounded number of tries", async () => {
    const { runRateLimitRecoveries } = await import("@/lib/throttleWindow");
    // Each failed load is found rate limited, then readable once the limit lifts.
    let refused = true;
    authenticatedFetch.mockImplementation(async () => {
      const status = refused ? 429 : 200;
      refused = !refused;
      return new Response(null, { status });
    });
    render(<SessionImage path={imagePath("flaky")} alt="flaky" />);
    const source = () => screen.getByRole("img", { name: "flaky" }).getAttribute("src");

    /* oxlint-disable no-await-in-loop */
    for (let failure = 0; failure < 8; failure += 1) {
      const probesBefore = authenticatedFetch.mock.calls.length;
      fireEvent.error(screen.getByRole("img", { name: "flaky" }));
      await act(async () => {
        await Promise.resolve();
      });
      if (authenticatedFetch.mock.calls.length > probesBefore) {
        await act(async () => {
          await runRateLimitRecoveries();
        });
      }
    }
    /* oxlint-enable no-await-in-loop */

    expect(source()).toBe(`${imagePath("flaky")}?reload=3`);
    // Two reads per reload; the failures past the cap read nothing.
    expect(authenticatedFetch).toHaveBeenCalledTimes(6);
  });
});

describe("SessionUpdatesProvider", () => {
  const LIST_KEY = ["conversations", "", false];
  let client: QueryClient;
  let invalidate: MockInstance<QueryClient["invalidateQueries"]>;
  let round: Deferred<void>;

  function row(id: string): Conversation {
    return {
      id,
      object: "conversation",
      title: null,
      created_at: 0,
      updated_at: 0,
      labels: {},
      permission_level: 100,
    };
  }

  function listRows(): Conversation[] {
    const data = client.getQueryData<ConversationsInfiniteData>(LIST_KEY);
    return data?.pages.flatMap((page) => page.data) ?? [];
  }

  function mountProvider() {
    return render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  function deliver(frame: unknown): void {
    act(() => {
      for (const listener of socket.frameListeners) listener(frame);
    });
  }

  /** Reconcile rounds over every list that have started. */
  const fullRounds = () =>
    invalidate.mock.calls.filter(([filters]) => {
      const key = filters?.queryKey;
      return Array.isArray(key) && key[0] === "project-sessions";
    }).length;

  /** Everything the provider does outside React: refetches and watch-set pushes. */
  const activity = () => invalidate.mock.calls.length + socket.setWatched.mock.calls.length;

  const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

  beforeEach(() => {
    vi.useFakeTimers();
    socket.frameListeners.clear();
    socket.statusListeners.clear();
    socket.setWatched.mockClear();
    socket.start.mockClear();
    socket.stop.mockClear();
    // Seeded rows have no observer, so they need a cache lifetime to survive the test.
    client = createInvariantQueryClient({ gcTime: Number.POSITIVE_INFINITY });
    client.setQueryData<ConversationsInfiniteData>(LIST_KEY, {
      pages: [
        {
          data: [row("conv_a"), row("conv_b")],
          first_id: "conv_a",
          last_id: "conv_b",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    });
    // Each reconcile round stays in flight until the test settles it.
    round = createDeferred();
    invalidate = vi.spyOn(client, "invalidateQueries").mockImplementation(() => round.promise);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("applies frames in the order they arrive", () => {
    mountProvider();

    deliver({ type: "changed", items: [{ id: "conv_a", title: "First title" }] });
    deliver({ type: "changed", items: [{ id: "conv_a", title: "Second title" }] });
    deliver({ type: "removed", ids: ["conv_b"] });
    deliver({ type: "changed", items: [{ id: "conv_a", updated_at: 7 }] });

    // The later title stands, the later frame keeps it, and the removal holds.
    expect(listRows()).toMatchObject([{ id: "conv_a", title: "Second title", updated_at: 7 }]);
    expect(listRows()).toHaveLength(1);
  });

  it("runs one reconcile round at a time, folding requests made meanwhile into the next", async () => {
    mountProvider();

    for (let request = 0; request < 5; request += 1) deliver({ type: "access_changed" });
    expect(fullRounds()).toBe(0);
    await advance(RECONCILE_DEBOUNCE_MS);
    expect(fullRounds()).toBe(1);

    // Requests during the round wait for it, however long it runs.
    for (let request = 0; request < 5; request += 1) deliver({ type: "access_changed" });
    await advance(10 * RECONCILE_MIN_GAP_MS);
    expect(fullRounds()).toBe(1);

    round.resolve();
    await advance(60_000);
    expect(fullRounds()).toBe(2);
  });

  it("detaches from the socket and both caches on unmount", () => {
    const queryCache = client.getQueryCache();
    const mutationCache = client.getMutationCache();
    const view = mountProvider();
    expect(socket.frameListeners.size).toBe(1);
    expect(socket.statusListeners.size).toBe(1);
    expect(queryCache.hasListeners()).toBe(true);

    view.unmount();

    expect(socket.frameListeners.size).toBe(0);
    expect(socket.statusListeners.size).toBe(0);
    expect(queryCache.hasListeners()).toBe(false);
    expect(mutationCache.hasListeners()).toBe(false);
    expect(socket.stop).toHaveBeenCalledTimes(socket.start.mock.calls.length);
  });

  describeUnmountSafeAsync("SessionUpdatesProvider", {
    mount: async () => {
      const view = mountProvider();
      // A round in flight, a second one requested, and a watch-set push pending.
      deliver({ type: "access_changed" });
      await advance(RECONCILE_DEBOUNCE_MS);
      deliver({ type: "access_changed" });
      deliver({ type: "changed", items: [{ id: "conv_a", title: "Renamed" }] });
      expect(fullRounds()).toBe(1);
      return view;
    },
    settle: async (outcome) => {
      if (outcome === "resolve") round.resolve();
      else round.reject(new Error("refetch failed"));
      // Long enough for every debounce, round gap and periodic reconcile to have fired.
      await advance(5 * 60_000);
      // Cache writes after unmount reach no one either.
      client.setQueryData(["conversations", "later", false], { pages: [], pageParams: [] });
      await advance(60_000);
    },
    activity,
  });
});
