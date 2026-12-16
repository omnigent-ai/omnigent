// Guards the re-read pass for reads that gave up on a transient failure: what it re-reads, how often, and when it stops.
import { InfiniteQueryObserver, QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as CapabilitiesModule from "./capabilities";

import { ApiError } from "./apiError";
import {
  deferToSharedRetry,
  narrowSharedRetry,
  QUERY_QUICK_RETRIES,
  readTransientReadRetriesFrom,
  shouldRetryQuery,
} from "./queryRetry";
import { noteRateLimited, resetRateLimitWindowForTests } from "./throttleWindow";
import { recoverTransientRead, startTransientReadRecovery } from "./transientReadRecovery";

const flag = vi.hoisted(() => ({ on: true, listeners: new Set<() => void>() }));
vi.mock("./capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  transientReadRetriesEnabled: () => flag.on,
  subscribeServerInfo: (listener: () => void) => {
    flag.listeners.add(listener);
    return () => flag.listeners.delete(listener);
  },
}));

/** Turn the flag on or off the way new server info does. */
function setFlag(on: boolean) {
  flag.on = on;
  for (const listener of flag.listeners) listener();
}

// A pass comes after the budget's capped wait: 30 s, jittered to 15–45 s (30 s here).
const PASS_MS = 30_000;
// Reads of a transient failure before it gives up: the first and its quick retries.
const GAVE_UP = 1 + QUERY_QUICK_RETRIES;
// Long enough for those tries, with no delay between them, to run.
const GIVE_UP_MS = 100;

let client: QueryClient;
let stop: () => void;
let unobserve: (() => void)[];

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  flag.on = true;
  flag.listeners.clear();
  // The queries' own retries keep the quick count, so a read gives up after GAVE_UP tries.
  readTransientReadRetriesFrom(() => false);
  client = new QueryClient({
    defaultOptions: { queries: { retry: shouldRetryQuery, retryDelay: 0 } },
  });
  stop = startTransientReadRecovery(client);
  unobserve = [];
});

afterEach(() => {
  stop();
  for (const done of unobserve) done();
  client.clear();
  resetRateLimitWindowForTests();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/** Watch a query the way a panel on screen does; returns its fetcher. */
function onScreen(
  key: string,
  fetcher: () => Promise<string>,
  retry?: false | ((failureCount: number, error: unknown) => boolean),
) {
  const queryFn = vi.fn(fetcher);
  const options = retry === undefined ? {} : { retry };
  const observer = new QueryObserver(client, { queryKey: [key], queryFn, ...options });
  unobserve.push(observer.subscribe(() => {}));
  return queryFn;
}

async function settle(ms: number) {
  await vi.advanceTimersByTimeAsync(ms);
}

const badGateway = async (): Promise<string> => {
  throw new Error("502 Bad Gateway");
};

describe("startTransientReadRecovery", () => {
  it("reads again a read that gave up on a 502, once the gateway answers", async () => {
    let up = false;
    const read = onScreen("list", async () => {
      if (!up) throw new Error("502 Bad Gateway");
      return "data";
    });
    await settle(GIVE_UP_MS);
    expect(client.getQueryState(["list"])?.status).toBe("error");
    expect(read).toHaveBeenCalledTimes(GAVE_UP);

    up = true;
    await settle(PASS_MS);
    expect(client.getQueryData(["list"])).toBe("data");
    expect(read).toHaveBeenCalledTimes(GAVE_UP + 1);

    // Nothing is failed any more, so nothing more is sent.
    await settle(10 * PASS_MS);
    expect(read).toHaveBeenCalledTimes(GAVE_UP + 1);
  });

  it("sends one request per pass while the outage lasts", async () => {
    const reads = ["a", "b", "c"].map((key) =>
      onScreen(key, async () => {
        throw new ApiError("Service Unavailable", 503, null);
      }),
    );
    await settle(GIVE_UP_MS);
    const sent = () => reads.reduce((total, read) => total + read.mock.calls.length, 0);
    expect(sent()).toBe(3 * GAVE_UP);
    await settle(PASS_MS);
    expect(sent()).toBe(3 * GAVE_UP + 1);
    await settle(PASS_MS);
    expect(sent()).toBe(3 * GAVE_UP + 2);
    expect(client.getQueryState(["a"])?.status).toBe("error");
  });

  it("keeps the paced wait after a pass that failed again, though new server info arrives", async () => {
    const reads = ["a", "b"].map((key) => onScreen(key, badGateway));
    await settle(GIVE_UP_MS);
    const sent = () => reads.reduce((total, read) => total + read.mock.calls.length, 0);
    await settle(PASS_MS);
    expect(sent()).toBe(2 * GAVE_UP + 1);
    // "b" is past due, but the pass that just failed set a whole backoff.
    setFlag(true);
    await settle(PASS_MS - 1_000);
    expect(sent()).toBe(2 * GAVE_UP + 1);
    await settle(1_000);
    expect(sent()).toBe(2 * GAVE_UP + 2);
  });

  it("doesn't let one route that stays down hold back the others", async () => {
    const down = onScreen("down", badGateway);
    await settle(GIVE_UP_MS);
    let up = false;
    const back = onScreen("back", async () => {
      if (!up) throw new Error("502 Bad Gateway");
      return "data";
    });
    await settle(GIVE_UP_MS);
    up = true;
    // The first pass tries the older failure, which fails again and goes to the back.
    await settle(PASS_MS);
    expect(down).toHaveBeenCalledTimes(GAVE_UP + 1);
    await settle(PASS_MS);
    expect(client.getQueryData(["back"])).toBe("data");
    expect(back).toHaveBeenCalledTimes(GAVE_UP + 1);
  });

  it("leaves a 404, a 500 and reads off screen to their own Retry", async () => {
    const missing = onScreen("missing", async () => {
      throw new ApiError("Not found", 404, null);
    });
    const bug = onScreen("bug", async () => {
      throw new Error("500 Internal Server Error");
    });
    await settle(GIVE_UP_MS);
    // Read once with no panel watching it, e.g. a prefetch or a page left behind.
    const gone = vi.fn(badGateway);
    void client.prefetchQuery({ queryKey: ["gone"], queryFn: gone });

    await settle(3 * PASS_MS);
    expect(missing).toHaveBeenCalledTimes(1);
    expect(bug).toHaveBeenCalledTimes(3);
    expect(gone).toHaveBeenCalledTimes(GAVE_UP);
    expect(client.getQueryState(["missing"])?.status).toBe("error");
  });

  it("leaves a read that sets its own retry to its own schedule", async () => {
    const polled = onScreen("polled", badGateway, false);
    await settle(3 * PASS_MS);
    expect(polled).toHaveBeenCalledTimes(1);
  });

  it("leaves it to its own schedule when only a disabled panel is on the shared rule", async () => {
    const idle = new QueryObserver(client, {
      queryKey: ["polled"],
      queryFn: badGateway,
      enabled: () => false,
    });
    unobserve.push(idle.subscribe(() => {}));
    const polled = onScreen("polled", badGateway, false);
    await settle(3 * PASS_MS);
    expect(polled).toHaveBeenCalledTimes(1);
  });

  it("ends the pass at a read that now fails for good", async () => {
    let gone = false;
    const a = onScreen("a", async () => {
      if (gone) throw new ApiError("Not found", 404, null);
      throw new Error("502 Bad Gateway");
    });
    await settle(GIVE_UP_MS);
    const b = onScreen("b", badGateway);
    await settle(GIVE_UP_MS);
    // Hold the first pass, so both reads are due at the next one.
    setFlag(false);
    await settle(PASS_MS);
    gone = true;
    setFlag(true);
    await settle(PASS_MS);
    expect(a).toHaveBeenCalledTimes(GAVE_UP + 1);
    expect(b).toHaveBeenCalledTimes(GAVE_UP);
    expect(client.getQueryState(["a"])?.status).toBe("error");
  });

  it("gives a read that just gave up its own backoff, though an earlier pass is due", async () => {
    const early = onScreen("early", badGateway);
    await settle(GIVE_UP_MS);
    await settle(PASS_MS - 2_000);
    const late = onScreen("late", badGateway);
    await settle(GIVE_UP_MS);
    // The read that set the pass leaves the screen before it comes.
    unobserve[0]();
    await settle(2_000);
    expect(late).toHaveBeenCalledTimes(GAVE_UP);
    // Its own 30 s from when it gave up.
    await settle(PASS_MS - 2_000);
    expect(late).toHaveBeenCalledTimes(GAVE_UP + 1);
    expect(early).toHaveBeenCalledTimes(GAVE_UP);
  });

  it("waits a longer Retry-After before the pass", async () => {
    const read = onScreen("slow", async () => {
      throw new ApiError("Service Unavailable", 503, null, 60_000);
    });
    await settle(GIVE_UP_MS);
    // A 60 s hint, stretched by up to a quarter: 67.5 s here, past the 30 s backoff.
    await settle(PASS_MS + 30_000);
    expect(read).toHaveBeenCalledTimes(GAVE_UP);
    await settle(10_000);
    expect(read).toHaveBeenCalledTimes(GAVE_UP + 1);
  });

  it("doesn't hold a read due sooner behind a pass waiting out another's Retry-After", async () => {
    let up = false;
    const hinted = onScreen("hinted", async () => {
      if (!up) throw new ApiError("Service Unavailable", 503, null, 60_000);
      return "data";
    });
    await settle(GIVE_UP_MS);
    const plain = onScreen("plain", async () => {
      if (!up) throw new Error("502 Bad Gateway");
      return "data";
    });
    await settle(GIVE_UP_MS);
    up = true;
    // Its own 30 s, not the hinted read's 67.5 s.
    await settle(PASS_MS);
    expect(client.getQueryData(["plain"])).toBe("data");
    expect(plain).toHaveBeenCalledTimes(GAVE_UP + 1);
    expect(hinted).toHaveBeenCalledTimes(GAVE_UP);
    // The hinted read still waits out its hint, then loads.
    await settle(40_000);
    expect(client.getQueryData(["hinted"])).toBe("data");
  });

  it("holds a read until its own Retry-After, even when an earlier pass is due", async () => {
    let up = false;
    const early = onScreen("early", async () => {
      if (!up) throw new Error("502 Bad Gateway");
      return "data";
    });
    await settle(GIVE_UP_MS);
    await settle(10_000);
    const hinted = onScreen("hinted", async () => {
      if (!up) throw new ApiError("Service Unavailable", 503, null, 60_000);
      return "data";
    });
    await settle(GIVE_UP_MS);
    up = true;
    // The pass due at 30 s reloads the early read and leaves the hinted one alone.
    await settle(PASS_MS - 10_000);
    expect(client.getQueryData(["early"])).toBe("data");
    expect(hinted).toHaveBeenCalledTimes(GAVE_UP);
    // Its hint, 60 s stretched to 67.5 s here, ends about 77.7 s in.
    await settle(37_000);
    expect(hinted).toHaveBeenCalledTimes(GAVE_UP);
    await settle(12_000);
    expect(client.getQueryData(["hinted"])).toBe("data");
    expect(early).toHaveBeenCalledTimes(GAVE_UP + 1);
  });

  it("sends nothing while the page is rate limited", async () => {
    const read = onScreen("list", badGateway);
    await settle(GIVE_UP_MS);
    // A 429 elsewhere opens the page's window just before the pass is due.
    await settle(PASS_MS - 1_000);
    noteRateLimited(60_000);
    await settle(2_000);
    expect(read).toHaveBeenCalledTimes(GAVE_UP);
    expect(client.getQueryState(["list"])?.status).toBe("error");
  });

  it("doesn't pass sooner than the backoff for a short Retry-After", async () => {
    const read = onScreen("soon", async () => {
      throw new ApiError("Service Unavailable", 503, null, 1_000);
    });
    await settle(GIVE_UP_MS);
    await settle(PASS_MS - 1_000);
    expect(read).toHaveBeenCalledTimes(GAVE_UP);
    await settle(1_000);
    expect(read).toHaveBeenCalledTimes(GAVE_UP + 1);
  });

  it.each([
    ["stopped", () => stop()],
    ["turned off", () => (flag.on = false)],
  ])("sends nothing more once %s during a pass", async (_case, turnOff) => {
    let answer: ((value: string) => void) | undefined;
    let first = true;
    const a = onScreen("a", async () => {
      if (first) throw new Error("502 Bad Gateway");
      return new Promise<string>((resolve) => {
        answer = resolve;
      });
    });
    await settle(GIVE_UP_MS);
    const b = onScreen("b", badGateway);
    await settle(GIVE_UP_MS);
    first = false;
    await settle(PASS_MS);
    // The pass is waiting on a's re-read.
    expect(a).toHaveBeenCalledTimes(GAVE_UP + 1);
    turnOff();
    answer?.("data");
    await settle(0);
    expect(b).toHaveBeenCalledTimes(GAVE_UP);
    await settle(3 * PASS_MS);
    expect(b).toHaveBeenCalledTimes(GAVE_UP);
  });

  it("recovers once the flag turns on, if it was off when the read gave up", async () => {
    flag.on = false;
    let up = false;
    const read = onScreen("list", async () => {
      if (!up) throw new Error("502 Bad Gateway");
      return "data";
    });
    await settle(3 * PASS_MS);
    expect(read).toHaveBeenCalledTimes(GAVE_UP);
    up = true;
    setFlag(true);
    await settle(PASS_MS);
    expect(client.getQueryData(["list"])).toBe("data");
  });

  it("does nothing with transient_read_retries off, and keeps no timer", async () => {
    flag.on = false;
    const scans = vi.spyOn(client.getQueryCache(), "findAll");
    const read = onScreen("list", badGateway);
    await settle(3 * PASS_MS);
    expect(read).toHaveBeenCalledTimes(GAVE_UP);
    expect(client.getQueryState(["list"])?.status).toBe("error");
    // No pass was scheduled: nothing scanned the cache for reads that gave up.
    expect(scans).not.toHaveBeenCalled();
  });

  it("drops a pending pass when the flag turns off", async () => {
    const read = onScreen("list", badGateway);
    await settle(GIVE_UP_MS);
    const pending = vi.getTimerCount();
    setFlag(false);
    expect(vi.getTimerCount()).toBe(pending - 1);
    const scans = vi.spyOn(client.getQueryCache(), "findAll");
    await settle(3 * PASS_MS);
    expect(read).toHaveBeenCalledTimes(GAVE_UP);
    expect(scans).not.toHaveBeenCalled();
  });

  it("reads again a read whose own retry narrows the shared rule", async () => {
    let up = false;
    const read = onScreen(
      "search",
      async () => {
        if (!up) throw new Error("502 Bad Gateway");
        return "data";
      },
      narrowSharedRetry(() => false),
    );
    await settle(GIVE_UP_MS);
    expect(read).toHaveBeenCalledTimes(GAVE_UP);
    up = true;
    await settle(PASS_MS);
    expect(client.getQueryData(["search"])).toBe("data");
  });

  it("leaves a search that timed out on the client to its own Retry", async () => {
    const read = onScreen(
      "search",
      async () => {
        throw new DOMException("The operation timed out.", "TimeoutError");
      },
      narrowSharedRetry((error) => error instanceof DOMException && error.name === "TimeoutError"),
    );
    await settle(GIVE_UP_MS);
    expect(read).toHaveBeenCalledTimes(1);
    await settle(3 * PASS_MS);
    expect(read).toHaveBeenCalledTimes(1);
    expect(client.getQueryState(["search"])?.status).toBe("error");
  });

  it("reads again a read whose own retry defers other failures to the shared rule", async () => {
    let up = false;
    const read = onScreen(
      "tree",
      async () => {
        if (!up) throw new Error("502 Bad Gateway");
        return "data";
      },
      deferToSharedRetry(() => undefined),
    );
    await settle(GIVE_UP_MS);
    expect(read).toHaveBeenCalledTimes(GAVE_UP);
    up = true;
    await settle(PASS_MS);
    expect(client.getQueryData(["tree"])).toBe("data");
  });

  it("reads again only the next page of a list whose next page gave up", async () => {
    let up = true;
    const queryFn = vi.fn(async ({ pageParam }: { pageParam: number }) => {
      if (!up) throw new Error("502 Bad Gateway");
      return pageParam;
    });
    const observer = new InfiniteQueryObserver(client, {
      queryKey: ["pages"],
      queryFn,
      initialPageParam: 1,
      getNextPageParam: (last: number) => (last < 3 ? last + 1 : undefined),
    });
    unobserve.push(observer.subscribe(() => {}));
    await settle(GIVE_UP_MS);
    up = false;
    void observer.fetchNextPage();
    await settle(GIVE_UP_MS);
    expect(observer.getCurrentResult().isFetchNextPageError).toBe(true);
    queryFn.mockClear();

    up = true;
    await settle(PASS_MS);
    // One request, for page 2, not a re-read of page 1 too.
    expect(queryFn.mock.calls.map(([context]) => context.pageParam)).toEqual([2]);
    expect(client.getQueryData<{ pages: number[] }>(["pages"])?.pages).toEqual([1, 2]);
  });

  it("reads again a read handed over that isn't a query, until it's withdrawn", async () => {
    const reread = vi.fn(async () => {});
    const withdraw = recoverTransientRead(new Error("502 Bad Gateway"), reread);
    await settle(PASS_MS);
    expect(reread).toHaveBeenCalledTimes(1);
    withdraw();
    await settle(3 * PASS_MS);
    expect(reread).toHaveBeenCalledTimes(1);
  });

  it("takes a handed-over read in failure order, one request per pass", async () => {
    const query = onScreen("list", badGateway);
    await settle(GIVE_UP_MS);
    const reread = vi.fn(async () => {});
    const withdraw = recoverTransientRead(new Error("502 Bad Gateway"), reread);
    await settle(PASS_MS);
    // The query failed first and fails again, which ends the pass.
    expect(query).toHaveBeenCalledTimes(GAVE_UP + 1);
    expect(reread).not.toHaveBeenCalled();
    await settle(PASS_MS);
    expect(reread).toHaveBeenCalledTimes(1);
    withdraw();
  });

  it("lets a handed-over read go once a re-read goes through", async () => {
    // Its owner hasn't withdrawn it yet, e.g. a list with nothing left to send.
    const reread = vi.fn(async () => {});
    recoverTransientRead(new Error("502 Bad Gateway"), reread);
    await settle(PASS_MS);
    expect(reread).toHaveBeenCalledTimes(1);
    await settle(3 * PASS_MS);
    expect(reread).toHaveBeenCalledTimes(1);
  });

  it("doesn't take a handed-over read that failed for good", async () => {
    const notFound = vi.fn(async () => {});
    const withdraw = recoverTransientRead(new ApiError("gone", 404, null), notFound);
    await settle(3 * PASS_MS);
    expect(notFound).not.toHaveBeenCalled();
    withdraw();
  });

  it("sends a handed-over read only once the flag is on", async () => {
    flag.on = false;
    const reread = vi.fn(async () => {});
    const withdraw = recoverTransientRead(new Error("502 Bad Gateway"), reread);
    await settle(3 * PASS_MS);
    expect(reread).not.toHaveBeenCalled();
    setFlag(true);
    await settle(PASS_MS);
    expect(reread).toHaveBeenCalledTimes(1);
    withdraw();
  });
});
