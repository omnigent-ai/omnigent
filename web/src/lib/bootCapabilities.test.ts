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
        logos: { main: "/logo", loading: null, favicon: null, sidebar: null },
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

// Shared by the /v1/info and /v1/me boot gates in main.tsx: both must be
// awaited before first render, and neither may deadlock first paint.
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

describe("followServerInfo", () => {
  function throttled(): Response {
    return {
      ok: false,
      status: 429,
      statusText: "",
      headers: new Headers({ "Retry-After": "0" }),
      json: async () => ({ error: { code: "rate_limited", message: "Too many requests" } }),
    } as unknown as Response;
  }

  function answered(): Response {
    return {
      ok: true,
      status: 200,
      statusText: "OK",
      json: async () => ({ features: { workflows: true } }),
    } as unknown as Response;
  }

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  async function freshProbe() {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(throttled()).mockResolvedValueOnce(answered()),
    );
    vi.resetModules();
    const capabilities = await import("./capabilities");
    const boot = await import("./bootCapabilities");
    return { ...capabilities, ...boot, settled: capabilities.resolveServerInfo() };
  }

  it("applies a retry that answered before it started following", async () => {
    const {
      BOOT_FALLBACK_SERVER_INFO: freshFallback,
      followServerInfo,
      getCachedServerInfo,
      settled,
    } = await freshProbe();
    expect(await settled).toBe(freshFallback);
    // Past the first retry's wait: a 1 s backoff jittered to at most 1.5 s, which the
    // page's rate-limit wait stretches by up to a quarter.
    await vi.advanceTimersByTimeAsync(1_875);
    const recovered = getCachedServerInfo();
    expect(recovered).not.toBe(freshFallback);

    const setInfo = vi.fn();
    followServerInfo(settled, setInfo);
    await vi.advanceTimersByTimeAsync(0);
    expect(setInfo).toHaveBeenLastCalledWith(recovered);
    expect(setInfo).not.toHaveBeenCalledWith(freshFallback);
  });

  it("follows the fallback with the retry's answer, and stops when asked", async () => {
    const {
      BOOT_FALLBACK_SERVER_INFO: freshFallback,
      followServerInfo,
      getCachedServerInfo,
      settled,
    } = await freshProbe();
    const setInfo = vi.fn();
    const stop = followServerInfo(settled, setInfo);
    await settled;
    expect(setInfo).toHaveBeenLastCalledWith(freshFallback);

    await vi.advanceTimersByTimeAsync(1_875);
    expect(setInfo).toHaveBeenLastCalledWith(getCachedServerInfo());
    expect(getCachedServerInfo()).not.toBe(freshFallback);
    stop();
  });
});
