import { afterEach, describe, expect, it, vi } from "vitest";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "./capabilities";
import {
  createBootServerInfo,
  SERVER_INFO_OFFLINE_FALLBACK,
  isBootFallbackInfo,
  withBootTimeout,
} from "./bootCapabilities";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

afterEach(() => {
  vi.useRealTimers();
});

describe("createBootServerInfo", () => {
  it("paints the timeout fallback then exposes the eventual real branding", async () => {
    vi.useFakeTimers();
    const probe = deferred<ServerInfo>();
    const boot = createBootServerInfo(probe.promise, 1500);
    const initialResult = vi.fn();
    void boot.initial.then(initialResult);

    await vi.advanceTimersByTimeAsync(1500);
    expect(initialResult).toHaveBeenCalledWith(SERVER_INFO_OFFLINE_FALLBACK);
    // The stand-in is not the deployment's answer, so curation stays pending.
    expect(isBootFallbackInfo(initialResult.mock.calls[0][0])).toBe(true);

    const branded = {
      ...SERVER_INFO_OFFLINE_FALLBACK,
      branding: {
        app_name: "Acme Agent",
        heading: "Build with Acme",
        logos: { main: "/logo", loading: null, favicon: null },
        powered_by: true,
      },
    } satisfies ServerInfo;
    probe.resolve(branded);

    await expect(boot.settled).resolves.toEqual(branded);
    expect(isBootFallbackInfo(await boot.settled)).toBe(false);
  });
});

describe("isBootFallbackInfo", () => {
  it.each([
    ["a stalled probe's offline stand-in as the fallback", SERVER_INFO_OFFLINE_FALLBACK, true],
    // A probe that failed outright is final: its unrestricted picker applies.
    ["a failed probe as an answer", FALLBACK_SERVER_INFO, false],
    // An older server reports no picker; its response is still an answer.
    ["an older server's response as an answer", { ...SERVER_INFO_OFFLINE_FALLBACK }, false],
  ])("reports %s", (_case, info, fallback) => {
    expect(isBootFallbackInfo(info)).toBe(fallback);
  });
});

// Shared probe deadlines do not block the immediate shell render.
describe("withBootTimeout", () => {
  it("resolves with the probe when it beats the timeout", async () => {
    await expect(withBootTimeout(Promise.resolve("alice"), null, 1500)).resolves.toBe("alice");
  });

  it("falls back when the probe hangs past the timeout", async () => {
    vi.useFakeTimers();
    const hung = new Promise<string | null>(() => {});
    const result = vi.fn();
    void withBootTimeout(hung, null, 1500).then(result);

    await vi.advanceTimersByTimeAsync(1500);

    expect(result).toHaveBeenCalledWith(null);
  });

  it("clears the timer once the probe settles", async () => {
    vi.useFakeTimers();
    const probe = deferred<string | null>();
    const settled = withBootTimeout(probe.promise, null, 1500);
    probe.resolve("alice");
    await expect(settled).resolves.toBe("alice");

    // A live timer here would keep the fallback armed (and hold the event
    // loop open) long after boot resolved.
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("boot probe deadline observations", () => {
  it.each([true, false])(
    "records one outcome at the deadline (probe scheduled first: %s)",
    async (probeFirst) => {
      vi.useFakeTimers();
      const outcome = vi.fn();
      const probe = deferred<string | null>();
      if (probeFirst) setTimeout(() => probe.resolve("viewer"), 1500);
      const value = withBootTimeout(probe.promise, null, 1500, outcome);
      if (!probeFirst) setTimeout(() => probe.resolve("viewer"), 1500);
      await vi.advanceTimersByTimeAsync(1500);
      await expect(value).resolves.toBe(probeFirst ? "viewer" : null);
      expect(outcome).toHaveBeenCalledExactlyOnceWith(probeFirst ? "resolved" : "timeout");
      expect(vi.getTimerCount()).toBe(0);
    },
  );

  it("reports resolved once and disarms the deadline", async () => {
    vi.useFakeTimers();
    const outcome = vi.fn();
    const value = withBootTimeout(Promise.resolve(null), null, 1500, outcome);
    expect(outcome).not.toHaveBeenCalled();
    await expect(value).resolves.toBeNull();
    await vi.advanceTimersByTimeAsync(1500);
    expect(outcome).toHaveBeenCalledExactlyOnceWith("resolved");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("reports a rejection without consuming or serializing the error", async () => {
    vi.useFakeTimers();
    const outcome = vi.fn();
    const error = new Error("probe failed");
    await expect(withBootTimeout(Promise.reject(error), null, 1500, outcome)).rejects.toBe(error);
    await vi.advanceTimersByTimeAsync(1500);
    expect(outcome).toHaveBeenCalledExactlyOnceWith("rejected");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("keeps a timed out identity probe timed out after a late resolution", async () => {
    vi.useFakeTimers();
    const outcome = vi.fn();
    const probe = deferred<string | null>();
    const value = withBootTimeout(probe.promise, null, 1500, outcome);
    await vi.advanceTimersByTimeAsync(1499);
    expect(outcome).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    await expect(value).resolves.toBeNull();
    probe.resolve("viewer");
    await probe.promise;
    expect(outcome).toHaveBeenCalledExactlyOnceWith("timeout");
  });

  it("retains the server-info deadline outcome while exposing its late result", async () => {
    vi.useFakeTimers();
    const outcome = vi.fn();
    const probe = deferred<ServerInfo>();
    const boot = createBootServerInfo(probe.promise, 1500, outcome);
    await vi.advanceTimersByTimeAsync(1500);
    await expect(boot.initial).resolves.toBe(SERVER_INFO_OFFLINE_FALLBACK);
    probe.resolve(FALLBACK_SERVER_INFO);
    await expect(boot.settled).resolves.toBe(FALLBACK_SERVER_INFO);
    expect(outcome).toHaveBeenCalledExactlyOnceWith("timeout");
  });

  it("does not report a late rejection after the timeout", async () => {
    vi.useFakeTimers();
    const outcome = vi.fn();
    let reject!: (error: Error) => void;
    const probe = new Promise<null>((_resolve, fail) => {
      reject = fail;
    });
    const value = withBootTimeout(probe, null, 1500, outcome);
    await vi.advanceTimersByTimeAsync(1500);
    await expect(value).resolves.toBeNull();
    reject(new Error("late failure"));
    await Promise.resolve();
    expect(outcome).toHaveBeenCalledExactlyOnceWith("timeout");
  });
});
