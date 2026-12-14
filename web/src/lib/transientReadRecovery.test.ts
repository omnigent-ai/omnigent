import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as CapabilitiesModule from "./capabilities";

import { ApiError } from "./sessionsApi";
import { startTransientReadRecovery } from "./transientReadRecovery";

const flag = vi.hoisted(() => ({ on: true }));
vi.mock("./capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  transientReadRetriesEnabled: () => flag.on,
}));

// A pass comes after the budget's capped wait: 30 s, jittered to 15–45 s (30 s here).
const PASS_MS = 30_000;

let client: QueryClient;
let stop: () => void;
let unobserve: (() => void)[];

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  flag.on = true;
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  stop = startTransientReadRecovery(client);
  unobserve = [];
});

afterEach(() => {
  stop();
  for (const done of unobserve) done();
  client.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/** Watch a query the way a panel on screen does; returns its fetcher. */
function onScreen(key: string, fetcher: () => Promise<string>) {
  const queryFn = vi.fn(fetcher);
  const observer = new QueryObserver(client, { queryKey: [key], queryFn });
  unobserve.push(observer.subscribe(() => {}));
  return queryFn;
}

async function settle(ms: number) {
  await vi.advanceTimersByTimeAsync(ms);
}

describe("startTransientReadRecovery", () => {
  it("reads again a read that gave up on a 502, once the gateway answers", async () => {
    let up = false;
    const read = onScreen("list", async () => {
      if (!up) throw new Error("502 Bad Gateway");
      return "data";
    });
    await settle(0);
    expect(client.getQueryState(["list"])?.status).toBe("error");

    up = true;
    await settle(PASS_MS);
    expect(client.getQueryData(["list"])).toBe("data");
    expect(read).toHaveBeenCalledTimes(2);

    // Nothing is failed any more, so nothing more is sent.
    await settle(10 * PASS_MS);
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("sends one request per pass while the outage lasts", async () => {
    const reads = ["a", "b", "c"].map((key) =>
      onScreen(key, async () => {
        throw new ApiError("Service Unavailable", 503, null);
      }),
    );
    await settle(0);
    const sent = () => reads.reduce((total, read) => total + read.mock.calls.length, 0);
    expect(sent()).toBe(3);
    await settle(PASS_MS);
    expect(sent()).toBe(4);
    await settle(PASS_MS);
    expect(sent()).toBe(5);
  });

  it("leaves a 404, a 500 and reads off screen to their own Retry", async () => {
    const missing = onScreen("missing", async () => {
      throw new ApiError("Not found", 404, null);
    });
    const bug = onScreen("bug", async () => {
      throw new Error("500 Internal Server Error");
    });
    await settle(0);
    // Read once with no panel watching it, e.g. a prefetch or a page left behind.
    const gone = vi.fn(async () => {
      throw new Error("502 Bad Gateway");
    });
    await client.prefetchQuery({ queryKey: ["gone"], queryFn: gone });

    await settle(3 * PASS_MS);
    expect(missing).toHaveBeenCalledTimes(1);
    expect(bug).toHaveBeenCalledTimes(1);
    expect(gone).toHaveBeenCalledTimes(1);
  });

  it("does nothing with transient_read_retries off", async () => {
    flag.on = false;
    const read = onScreen("list", async () => {
      throw new Error("502 Bad Gateway");
    });
    await settle(3 * PASS_MS);
    expect(read).toHaveBeenCalledTimes(1);
  });
});
