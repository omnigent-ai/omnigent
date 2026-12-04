import { QueryObserver } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AppQueryClient,
  MAX_FAILING_POLL_MS,
  MAX_SLOW_POLL_MS,
  politePollInterval,
} from "./appQueryClient";

afterEach(() => {
  vi.useRealTimers();
});

describe("politePollInterval", () => {
  const pace = (lastDurationMs: number, failures = 0) => ({
    startedAt: null,
    lastDurationMs,
    failures,
  });

  it("keeps the poll's own interval while answers are quick", () => {
    expect(politePollInterval(5_000, undefined)).toBe(5_000);
    expect(politePollInterval(5_000, pace(400))).toBe(5_000);
  });

  it("waits at least twice as long as a slow answer took, up to a cap", () => {
    expect(politePollInterval(5_000, pace(9_000))).toBe(18_000);
    expect(politePollInterval(5_000, pace(600_000))).toBe(MAX_SLOW_POLL_MS);
    // A poll already slower than the cap keeps its own interval.
    expect(politePollInterval(300_000, pace(600_000))).toBe(300_000);
  });

  it("doubles per failure in a row, up to a cap", () => {
    expect(politePollInterval(5_000, pace(100, 1))).toBe(10_000);
    expect(politePollInterval(5_000, pace(100, 3))).toBe(40_000);
    expect(politePollInterval(5_000, pace(100, 20))).toBe(MAX_FAILING_POLL_MS);
  });
});

describe("AppQueryClient", () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((done) => {
      resolve = done;
    });
    return { promise, resolve };
  }

  it("never cancels a fetch under way, and fetches once more after it answers", async () => {
    const client = new AppQueryClient();
    const first = deferred<number>();
    const signals: AbortSignal[] = [];
    let calls = 0;
    const observer = new QueryObserver(client, {
      queryKey: ["rows"],
      queryFn: ({ signal }) => {
        signals.push(signal);
        calls += 1;
        return calls === 1 ? first.promise : Promise.resolve(2);
      },
    });
    const unsubscribe = observer.subscribe(() => {});
    await vi.waitFor(() => expect(calls).toBe(1));
    // Two refreshes while the first fetch is out: no cancel, one fetch owed.
    void client.invalidateQueries({ queryKey: ["rows"] });
    void client.invalidateQueries({ queryKey: ["rows"] });
    expect(signals[0].aborted).toBe(false);
    expect(calls).toBe(1);
    first.resolve(1);
    await vi.waitFor(() => expect(client.getQueryData(["rows"])).toBe(2));
    expect(calls).toBe(2);
    unsubscribe();
  });

  it("still cancels when a caller asks to", async () => {
    const client = new AppQueryClient();
    const signals: AbortSignal[] = [];
    const observer = new QueryObserver(client, {
      queryKey: ["rows"],
      queryFn: ({ signal }) => {
        signals.push(signal);
        return new Promise<number>(() => {});
      },
    });
    const unsubscribe = observer.subscribe(() => {});
    await vi.waitFor(() => expect(signals).toHaveLength(1));
    client.setQueryData(["rows"], 0);
    void client.refetchQueries({ queryKey: ["rows"] }, { cancelRefetch: true });
    expect(signals[0].aborted).toBe(true);
    unsubscribe();
  });

  it("stretches a poll after a slow answer and lets it catch up when the tab shows", async () => {
    vi.useFakeTimers();
    const client = new AppQueryClient();
    const polled = client.defaultQueryOptions({
      queryKey: ["polled"],
      queryFn: () =>
        new Promise<number>((done) => {
          setTimeout(() => done(1), 9_000);
        }),
      refetchInterval: 5_000,
    });
    expect(polled.refetchOnWindowFocus).toBe(true);
    const query = client.getQueryCache().build(client, polled);
    const interval = polled.refetchInterval as (q: typeof query) => number;
    expect(interval(query)).toBe(5_000);
    const fetched = query.fetch();
    await vi.advanceTimersByTimeAsync(9_000);
    await fetched;
    expect(interval(query)).toBe(18_000);
    // Already-defaulted options pass through unchanged, and unpolled ones stay as set.
    expect(client.defaultQueryOptions(polled)).toBe(polled);
    const quiet = client.defaultQueryOptions({ queryKey: ["quiet"], refetchOnWindowFocus: false });
    expect(quiet.refetchOnWindowFocus).toBe(false);
    expect(quiet.refetchInterval).toBeUndefined();
  });
});
