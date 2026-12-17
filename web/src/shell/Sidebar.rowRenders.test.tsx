// A session update re-renders only the row it changed, even while the hosts query is loading.
import { act, fireEvent, screen } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import type * as SessionIndicatorModule from "@/hooks/useSessionIndicatorState";
import * as sessionFamilies from "@/lib/sessionFamilies";
import { sessionRowsPage } from "@/lib/sidebarData";
import type { ConversationsInfiniteData } from "@/lib/sessionListCache";
import { renderSidebar, setSidebarWidth } from "@/test/sidebarTestHelpers";
import { conversation } from "@/test/sidebarMockHelpers";

const indicatorCalls = vi.hoisted(() => ({ count: 0 }));

// Each row calls this hook once per render, so its call count is the row render count.
vi.mock("@/hooks/useSessionIndicatorState", async (importOriginal) => {
  const actual = await importOriginal<typeof SessionIndicatorModule>();
  return {
    ...actual,
    useSessionIndicatorState: (...args: Parameters<typeof actual.useSessionIndicatorState>) => {
      indicatorCalls.count += 1;
      return actual.useSessionIndicatorState(...args);
    },
  };
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  indicatorCalls.count = 0;
});

/** Marks one session running in every cached list holding it; other rows keep their identity. */
function markRunning(queryClient: QueryClient, id: string) {
  for (const [key, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
    queryKey: ["conversations"],
  })) {
    if (!data) continue;
    queryClient.setQueryData(key, {
      ...data,
      pages: data.pages.map((page) => ({
        ...page,
        data: page.data.map((row: Conversation) =>
          row.id === id ? { ...row, status: "running" } : row,
        ),
      })),
    });
  }
}

describe("Sidebar row renders on a session update", () => {
  it.each([false, true])("bounds row work during loading (grouping: %s)", async (grouping) => {
    const sessions = Array.from({ length: 200 }, (_, index) =>
      conversation(`conv_${index}`, {
        title: `Session ${index}`,
        created_at: 1_700_000_000 + index,
        updated_at: 1_700_000_000 + index,
      }),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        // Never settles: hosts and projects stay loading, as on a slow first load.
        if (String(url).includes("/hosts") || String(url).includes("/projects")) {
          return new Promise(() => {});
        }
        return { ok: true, json: async () => sessionRowsPage(sessions) };
      }),
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderSidebar({ route: "/", features: { sidebar_grouping_ui: grouping }, queryClient });
    await screen.findByText("Session 100");
    await act(async () => {});

    // The section prepares props for every row before React can skip unchanged rows.
    const pinChecks = vi.spyOn(sessionFamilies, "isSessionPinned");
    const searches = vi.spyOn(Array.prototype, "indexOf");
    indicatorCalls.count = 0;
    await act(async () => {
      markRunning(queryClient, "conv_100");
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });

    const rowSearches = searches.mock.calls.filter(([row]) => row?.object === "conversation");
    searches.mockRestore();
    const pinSets = new Set(pinChecks.mock.calls.map(([, ids]) => ids).filter(Boolean));
    expect.soft(rowSearches.length).toBe(0);
    expect(pinSets.size).toBe(1);
    expect(indicatorCalls.count).toBeGreaterThan(0);
    expect(indicatorCalls.count).toBeLessThanOrEqual(5);
  });

  it("re-renders no rows when the sidebar resizes within one width band", async () => {
    const sessions = Array.from({ length: 3 }, (_, index) =>
      conversation(`conv_${index}`, { title: `Session ${index}` }),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).includes("/hosts") || String(url).includes("/projects")) {
          return new Promise(() => {});
        }
        return { ok: true, json: async () => sessionRowsPage(sessions) };
      }),
    );
    setSidebarWidth(280);
    renderSidebar({ route: "/", features: {} });
    await screen.findByText("Session 1");
    await act(async () => {});

    indicatorCalls.count = 0;
    setSidebarWidth(300);
    expect(indicatorCalls.count).toBe(0);
    setSidebarWidth(320);
    indicatorCalls.count = 0;
    setSidebarWidth(360);
    expect(indicatorCalls.count).toBe(0);
    // Back in the narrow band, the rows still open their panel on hover.
    setSidebarWidth(280);
    fireEvent.pointerEnter(screen.getByRole("link", { name: "Session 1" }), {
      pointerType: "mouse",
    });
    expect(screen.getByTestId("session-actions-panel")).toBeInTheDocument();
  });
});
