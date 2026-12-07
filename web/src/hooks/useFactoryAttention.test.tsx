// The real feed hook guards gated fetches, view-only clearing and shared cache updates.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { useFactoryAttention } from "./useFactoryAttention";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it.each([
  "off",
  "deployment-off",
  "viewer-off",
  "on",
  "clear-fails",
  "bulk-rate-limit",
  "between-batches",
  "delayed-404",
  "delayed-off",
  "delayed-unmount",
  "unsupported",
  "continuation",
] as const)(
  "fetches and clears only available, already-listed sessions (Factory=%s)",
  async (mode) => {
    if (
      mode === "unsupported" ||
      mode === "continuation" ||
      mode === "clear-fails" ||
      mode.startsWith("delayed-")
    )
      vi.useFakeTimers({ shouldAdvanceTime: true });
    const deployment = mode !== "off" && mode !== "deployment-off";
    let viewerEnabled = mode !== "off" && mode !== "viewer-off";
    const enabled = deployment && viewerEnabled;
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const item = {
      session_id: "s1",
      message_id: "m1",
      project_id: "p",
      project_name: "Board",
      title: "Review changes",
      status: "completed",
      updated_at: 100,
    };
    let pending = true;
    let clearFailed = false;
    let refetchFails = true;
    let available = true;
    let releaseBatch: (() => void) | undefined;
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      if (!available || mode === "unsupported") return new Response("Not found", { status: 404 });
      if (mode === "continuation" && _url.includes("after="))
        return new Response("Unavailable", { status: 503 });
      if (init?.method === "POST") {
        if (mode === "between-batches") {
          await new Promise<void>((resolve) => {
            releaseBatch = resolve;
          });
          const entries = JSON.parse(init.body as string).entries;
          return new Response(
            JSON.stringify({ cleared: entries, deferred: [], retry_after_seconds: 0 }),
          );
        }
        if (mode === "bulk-rate-limit" || mode.startsWith("delayed-"))
          return new Response("Slow down", { status: 429, headers: { "Retry-After": "60" } });
        if (mode === "clear-fails") {
          clearFailed = true;
          return new Response("unavailable", { status: 503 });
        }
        pending = false;
        return new Response(JSON.stringify({ cleared: true }));
      }
      if (clearFailed && refetchFails) return new Response("unavailable", { status: 503 });
      return new Response(
        JSON.stringify({
          data: pending ? [item] : [],
          next_cursor: mode === "continuation" ? "next" : null,
        }),
      );
    });
    vi.stubGlobal("fetch", fetcher);
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider
          info={{
            ...FALLBACK_SERVER_INFO,
            factory_available: deployment,
            features: { factory: viewerEnabled },
          }}
        >
          {children}
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
    const { result, rerender, unmount } = renderHook(
      ({ id }) => ({
        feed: useFactoryAttention(true),
        opened: useFactoryAttention(true, { id }, true),
      }),
      { wrapper, initialProps: { id: "unrelated" } },
    );
    if (!enabled) {
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 30);
        });
      });
      expect(fetcher).not.toHaveBeenCalled();
      expect(result.current.feed.items).toEqual([]);
    } else if (mode === "unsupported") {
      await waitFor(() => expect(result.current.feed.enabled).toBe(false));
      // Cross four polling intervals: unsupported endpoints must stay quiet.
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(result.current.feed.items).toEqual([]);
      expect(result.current.feed.isError).toBe(false);
      expect(fetcher).toHaveBeenCalledTimes(1);
    } else if (mode === "continuation") {
      await waitFor(() => expect(fetcher.mock.calls.length).toBeGreaterThanOrEqual(3), {
        timeout: 3000,
      });
      await waitFor(() => expect(result.current.feed.isError).toBe(true));
      // A failed continuation must not restart when the next poll would fire.
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(fetcher).toHaveBeenCalledTimes(3);
      expect(result.current.feed.items).toHaveLength(1);
    } else if (mode.startsWith("delayed-")) {
      // A retry waiting on Retry-After must respect a newly unsupported feed.
      await waitFor(() => expect(result.current.feed.items).toHaveLength(1));
      const acknowledge = result.current.feed.acknowledgeMany;
      await act(async () => {
        await acknowledge([item]);
      });
      let settled = false;
      const retry = acknowledge([item], Date.now() + 60_000).then((value) => {
        settled = true;
        return value;
      });
      if (mode === "delayed-unmount") {
        unmount();
      } else if (mode === "delayed-off") {
        viewerEnabled = false;
        rerender({ id: "unrelated" });
      } else {
        available = false;
        await act(() => vi.advanceTimersByTimeAsync(15_001));
        await waitFor(() => expect(result.current.feed.enabled).toBe(false));
      }
      await waitFor(() => expect(settled).toBe(true));
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      await retry;
      expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
    } else if (mode === "bulk-rate-limit" || mode === "between-batches") {
      // HTTP errors must retain both the failed batch and markers not submitted yet.
      await waitFor(() => expect(result.current.feed.items).toHaveLength(1));
      const targets = Array.from({ length: 101 }, (_, n) => ({
        ...item,
        session_id: `s${n}`,
        message_id: `m${n}`,
      }));
      if (mode === "between-batches") {
        const clearing = result.current.feed.acknowledgeMany(targets);
        await waitFor(() => expect(releaseBatch).toBeDefined());
        viewerEnabled = false;
        rerender({ id: "unrelated" });
        await act(async () => {
          releaseBatch!();
          expect(await clearing).toEqual({ remaining: targets.slice(100), retryAfterSeconds: 0 });
        });
        expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
      } else {
        await act(async () => {
          expect(await result.current.feed.acknowledgeMany(targets)).toEqual({
            remaining: targets,
            retryAfterSeconds: 60,
          });
        });
        expect(result.current.feed.items).toEqual([item]);
      }
    } else {
      await waitFor(() => expect(result.current.feed.items).toHaveLength(1));
      expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
      const reads = fetcher.mock.calls.length;
      rerender({ id: "another-unrelated" });
      expect(fetcher.mock.calls).toHaveLength(reads);
      rerender({ id: "s1" });
      await waitFor(() =>
        expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1),
      );
      if (mode !== "clear-fails")
        await waitFor(() => expect(result.current.feed.items).toHaveLength(0));
      const writes = fetcher.mock.calls.filter(([, init]) => init?.method === "POST");
      expect(writes).toHaveLength(1);
      expect(JSON.parse(writes[0]![1]!.body as string)).toEqual({ message_id: "m1" });
      if (mode === "clear-fails") {
        // A failed POST plus failed refresh must preserve the shared unread marker and recover.
        await waitFor(() => expect(result.current.feed.isError).toBe(true), { timeout: 3000 });
        expect(result.current.feed.items).toEqual([item]);
        expect(result.current.opened.items).toEqual([item]);
        const failedReads = fetcher.mock.calls.filter(([, init]) => init?.method !== "POST");
        expect(failedReads).toHaveLength(3);
        refetchFails = false;
        await act(() => vi.advanceTimersByTimeAsync(15_001));
        await waitFor(() => expect(result.current.feed.isSuccess).toBe(true));
        expect(result.current.feed.items).toEqual([item]);
        expect(fetcher.mock.calls.filter(([, init]) => init?.method !== "POST")).toHaveLength(4);
        expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
      }
    }
    client.clear();
  },
);
