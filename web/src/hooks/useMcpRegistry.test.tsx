import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { authorizeRegistryService, registryRequest, type RegistryService } from "@/lib/mcpRegistry";
import { useMcpRegistryCatalog, useRegistrySignIn } from "./useMcpRegistry";

vi.mock("@/lib/mcpRegistry", () => ({
  registryRequest: vi.fn(),
  authorizeRegistryService: vi.fn(),
}));

const tracker: RegistryService = {
  id: "tracker",
  title: "Tracker",
  description: "",
  auth: "oauth",
  connected: false,
  tools: [],
  connect_provider: "mcp-tracker",
};
const wiki: RegistryService = {
  ...tracker,
  id: "wiki",
  title: "Wiki",
  connect_provider: "mcp-wiki",
};

interface CatalogPage {
  data: RegistryService[];
  next_cursor?: string | null;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

describe("useMcpRegistryCatalog", () => {
  beforeEach(() => {
    vi.mocked(registryRequest).mockReset();
    vi.mocked(authorizeRegistryService).mockReset();
  });
  afterEach(cleanup);

  it("reads every page immediately with one signal and publishes only the complete catalog", async () => {
    const first = deferred<CatalogPage>();
    const second = deferred<CatalogPage>();
    vi.mocked(registryRequest)
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);
    const { result } = renderHook(() => useMcpRegistryCatalog());
    const signal = vi.mocked(registryRequest).mock.calls[0]![1]?.signal;
    expect(signal).toBeInstanceOf(AbortSignal);

    await act(async () => first.resolve({ data: [tracker], next_cursor: "next/page" }));
    expect(registryRequest).toHaveBeenNthCalledWith(2, "?after=next%2Fpage", { signal });
    expect(result.current.services).toEqual([]);
    expect(result.current.loading).toBe(true);

    await act(async () => second.resolve({ data: [wiki] }));
    expect(result.current.services).toEqual([tracker, wiki]);
    expect(result.current.loading).toBe(false);
    expect(result.current.error).toBeNull();
    expect(signal?.aborted).toBe(false);
  });

  it("does not read or refresh while disabled", async () => {
    const { result } = renderHook(() => useMcpRegistryCatalog(false));
    await act(async () => {
      expect(await result.current.refresh()).toBeUndefined();
      window.dispatchEvent(new Event("focus"));
    });
    expect(registryRequest).not.toHaveBeenCalled();
  });

  it.each(["disabled", "unmounted"] as const)(
    "aborts all overlapping reads when %s and never follows their remaining cursors",
    async (exit) => {
      // Ignore abort to cover an already-buffered response completing after cleanup.
      const pending = deferred<CatalogPage>();
      vi.mocked(registryRequest)
        .mockReturnValueOnce(pending.promise)
        .mockReturnValueOnce(pending.promise)
        .mockReturnValueOnce(pending.promise)
        .mockResolvedValue({ data: [wiki] });
      const { result, rerender, unmount } = renderHook(
        ({ enabled }) => useMcpRegistryCatalog(enabled),
        { initialProps: { enabled: true } },
      );
      let refresh!: Promise<RegistryService[] | undefined>;
      act(() => {
        window.dispatchEvent(new Event("focus"));
        refresh = result.current.refresh();
      });
      expect(registryRequest).toHaveBeenCalledTimes(3);
      const signals = vi.mocked(registryRequest).mock.calls.map(([, init]) => init?.signal);

      if (exit === "disabled") rerender({ enabled: false });
      else unmount();
      await act(async () => pending.resolve({ data: [tracker], next_cursor: "unread" }));
      expect(registryRequest).toHaveBeenCalledTimes(3);
      for (const signal of signals) expect(signal?.aborted).toBe(true);
      await expect(refresh).resolves.toBeUndefined();
      expect(result.current.services).toEqual([]);
      expect(result.current.error).toBeNull();
      act(() => window.dispatchEvent(new Event("focus")));
      expect(registryRequest).toHaveBeenCalledTimes(3);
    },
  );

  it.each(["response", "error"] as const)(
    "reopens immediately with a fresh signal and isolates the old %s",
    async (completion) => {
      const oldRead = deferred<CatalogPage>();
      const newRead = deferred<CatalogPage>();
      vi.mocked(registryRequest)
        .mockReturnValueOnce(oldRead.promise)
        .mockReturnValueOnce(newRead.promise);
      const { result, rerender } = renderHook(({ enabled }) => useMcpRegistryCatalog(enabled), {
        initialProps: { enabled: true },
      });
      const oldSignal = vi.mocked(registryRequest).mock.calls[0]![1]?.signal;
      rerender({ enabled: false });
      rerender({ enabled: true });
      expect(registryRequest).toHaveBeenCalledTimes(2);
      const newSignal = vi.mocked(registryRequest).mock.calls[1]![1]?.signal;
      expect(oldSignal?.aborted).toBe(true);
      expect(newSignal).not.toBe(oldSignal);
      expect(newSignal?.aborted).toBe(false);

      await act(async () => {
        if (completion === "response") oldRead.resolve({ data: [tracker], next_cursor: "old" });
        else oldRead.reject(new Error("Old catalog failed"));
      });
      expect(registryRequest).toHaveBeenCalledTimes(2);
      expect(result.current.services).toEqual([]);
      expect(result.current.loading).toBe(true);
      expect(result.current.error).toBeNull();

      await act(async () => newRead.resolve({ data: [wiki] }));
      expect(result.current.services).toEqual([wiki]);
      expect(result.current.loading).toBe(false);
      expect(result.current.error).toBeNull();
    },
  );

  it("retains the catalog on a genuine refresh error and clears the error after retry", async () => {
    vi.mocked(registryRequest).mockResolvedValueOnce({ data: [tracker] });
    const { result } = renderHook(() => useMcpRegistryCatalog());
    await waitFor(() => expect(result.current.loading).toBe(false));

    vi.mocked(registryRequest).mockRejectedValueOnce(new Error("Catalog unavailable"));
    await act(async () => {
      expect(await result.current.refresh()).toBeUndefined();
    });
    expect(result.current.services).toEqual([tracker]);
    expect(result.current.error).toBe("Catalog unavailable");
    expect(result.current.loading).toBe(false);

    vi.mocked(registryRequest).mockResolvedValueOnce({ data: [wiki] });
    await act(async () => {
      expect(await result.current.refresh()).toEqual([wiki]);
    });
    expect(result.current.services).toEqual([wiki]);
    expect(result.current.error).toBeNull();
  });

  it("lets sign-in confirmation finish through an overlapping focus refresh without overwriting it", async () => {
    const confirmation = deferred<CatalogPage>();
    const focus = deferred<CatalogPage>();
    const connectedTracker = { ...tracker, connected: true };
    vi.mocked(registryRequest)
      .mockResolvedValueOnce({ data: [tracker] })
      .mockReturnValueOnce(confirmation.promise)
      .mockReturnValueOnce(focus.promise);
    vi.mocked(authorizeRegistryService).mockResolvedValue(undefined);
    const { result } = renderHook(() => {
      const catalog = useMcpRegistryCatalog();
      return { catalog, signIn: useRegistrySignIn(catalog.refresh) };
    });
    await waitFor(() => expect(result.current.catalog.loading).toBe(false));

    let outcome!: Promise<boolean>;
    await act(async () => {
      outcome = result.current.signIn.signIn(tracker);
    });
    act(() => window.dispatchEvent(new Event("focus")));
    expect(registryRequest).toHaveBeenCalledTimes(3);
    for (const [, init] of vi.mocked(registryRequest).mock.calls)
      expect(init?.signal?.aborted).toBe(false);

    await act(async () => focus.resolve({ data: [connectedTracker, wiki] }));
    await act(async () => confirmation.resolve({ data: [connectedTracker] }));
    await expect(outcome).resolves.toBe(true);
    expect(result.current.catalog.services).toEqual([connectedTracker, wiki]);
    expect(result.current.signIn.error).toBeNull();
  });
});

/** A popup that resolves when the test says so and, like the real one, rejects on abort. */
function pendingPopup() {
  const signals: AbortSignal[] = [];
  let resolve!: () => void;
  vi.mocked(authorizeRegistryService).mockImplementation((_service, signal) => {
    signals.push(signal);
    return new Promise<void>((done, reject) => {
      resolve = done;
      signal.addEventListener("abort", () => reject(new Error("Sign-in cancelled.")), {
        once: true,
      });
    });
  });
  return { signals, finish: () => resolve() };
}

describe("useRegistrySignIn", () => {
  beforeEach(() => {
    vi.mocked(authorizeRegistryService).mockReset();
  });
  afterEach(cleanup);

  it("aborts the sign-in in flight when another starts", async () => {
    const popup = pendingPopup();
    const refresh = vi.fn().mockResolvedValue([{ ...wiki, connected: true }]);
    const { result } = renderHook(() => useRegistrySignIn(refresh));

    let first!: Promise<boolean>;
    act(() => {
      first = result.current.signIn(tracker);
    });
    expect(result.current.authorizing).toBe("tracker");
    let second!: Promise<boolean>;
    act(() => {
      second = result.current.signIn(wiki);
    });
    expect(popup.signals[0]!.aborted).toBe(true);
    expect(popup.signals[1]!.aborted).toBe(false);
    expect(result.current.authorizing).toBe("wiki");

    await act(async () => {
      popup.finish();
    });
    await expect(second).resolves.toBe(true);
    await expect(first).resolves.toBe(false);
    // The aborted attempt neither reports an error nor clears the newer state.
    expect(result.current.error).toBeNull();
    expect(result.current.authorizing).toBeNull();
  });

  it("cancels the sign-in in flight so its completion selects nothing", async () => {
    const popup = pendingPopup();
    const refresh = vi.fn().mockResolvedValue([{ ...tracker, connected: true }]);
    const { result } = renderHook(() => useRegistrySignIn(refresh));
    let pending!: Promise<boolean>;
    act(() => {
      pending = result.current.signIn(tracker);
    });
    act(() => result.current.cancel());
    expect(popup.signals[0]!.aborted).toBe(true);
    expect(result.current.authorizing).toBeNull();
    await expect(pending).resolves.toBe(false);
    expect(result.current.error).toBeNull();
  });

  it("aborts the sign-in when the owner unmounts", () => {
    const popup = pendingPopup();
    const { result, unmount } = renderHook(() => useRegistrySignIn(vi.fn()));
    act(() => {
      void result.current.signIn(tracker);
    });
    unmount();
    expect(popup.signals[0]!.aborted).toBe(true);
  });

  it("separates a catalog read that failed after the popup from a sign-in that did not take", async () => {
    vi.mocked(authorizeRegistryService).mockResolvedValue(undefined);
    const refresh = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useRegistrySignIn(refresh));

    let outcome!: Promise<boolean>;
    act(() => {
      outcome = result.current.signIn(tracker);
    });
    await expect(outcome).resolves.toBe(false);
    await waitFor(() =>
      expect(result.current.error).toEqual({
        id: "tracker",
        message: "Couldn’t confirm the connection. Please try again.",
      }),
    );
  });

  it("reports a service the popup finished for but the catalog still shows disconnected", async () => {
    vi.mocked(authorizeRegistryService).mockResolvedValue(undefined);
    const refresh = vi.fn().mockResolvedValue([tracker]);
    const { result } = renderHook(() => useRegistrySignIn(refresh));

    let outcome!: Promise<boolean>;
    act(() => {
      outcome = result.current.signIn(tracker);
    });
    await expect(outcome).resolves.toBe(false);
    await waitFor(() =>
      expect(result.current.error).toEqual({
        id: "tracker",
        message: "Account is not connected. Please try again.",
      }),
    );
    expect(result.current.authorizing).toBeNull();

    act(() => result.current.clearError());
    expect(result.current.error).toBeNull();
  });
});
