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
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it.each([
  "off",
  "deployment-off",
  "viewer-off",
  "on",
  "clear-fails",
  "unsupported",
  "continuation",
] as const)(
  "fetches and clears only available, already-listed sessions (Factory=%s)",
  async (mode) => {
    const deployment = mode !== "off" && mode !== "deployment-off";
    const viewerEnabled = mode !== "off" && mode !== "viewer-off";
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
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      if (mode === "unsupported") return new Response("Not found", { status: 404 });
      if (mode === "continuation" && _url.includes("after="))
        return new Response("Unavailable", { status: 503 });
      if (init?.method === "POST") {
        if (mode === "clear-fails") return new Response("unavailable", { status: 503 });
        pending = false;
        return new Response(JSON.stringify({ cleared: true }));
      }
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
    const { result, rerender } = renderHook(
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
      await waitFor(() => expect(fetcher).toHaveBeenCalled());
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 1200);
        });
      });
      expect(result.current.feed.items).toEqual([]);
      expect(result.current.feed.isError).toBe(false);
      expect(fetcher).toHaveBeenCalledTimes(1);
    } else if (mode === "continuation") {
      await waitFor(() => expect(fetcher.mock.calls.length).toBeGreaterThanOrEqual(3), {
        timeout: 3000,
      });
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 150);
        });
      });
      expect(fetcher).toHaveBeenCalledTimes(3);
      expect(result.current.feed.items).toHaveLength(1);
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
        await waitFor(() => expect(result.current.feed.items).toHaveLength(1));
        await act(async () => {
          await new Promise((resolve) => {
            setTimeout(resolve, 50);
          });
        });
        expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
      }
    }
    client.clear();
  },
);
