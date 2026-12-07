import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useAgents, useSessionAgent } from "./useAgents";

// The picker's session discovery reads the sidebar's Mine list. These tests make
// that list fail on purpose.
const sidebar = vi.hoisted(() => ({
  mine: {
    data: undefined as unknown,
    error: null as Error | null,
    isError: false,
  },
}));
vi.mock("./useSidebarData", () => ({ useSidebarData: () => ({ mine: sidebar.mine }) }));

const fetchMock = vi.fn();

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("useSessionAgent", () => {
  it.each([
    { wire: { loads_user_settings: false }, expected: false },
    // Older servers omit the field, which the composer reads as loading user settings.
    { wire: {}, expected: undefined },
  ])("keeps whether the agent loads user settings: %j", async ({ wire, expected }) => {
    fetchMock.mockResolvedValue({
      ok: true,
      status: 200,
      statusText: "OK",
      json: async () => ({ id: "ag_1", object: "agent", name: "sdk", ...wire }),
    } as unknown as Response);

    const { result } = renderHook(() => useSessionAgent("conv_1"), { wrapper });

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/sessions/conv_1/agent");
    expect(result.current.data?.loads_user_settings).toBe(expected);
  });
});

describe("useAgents", () => {
  const catalogRow = {
    id: "ag_builtin",
    name: "claude-native",
    harness: "claude-native",
    builtin: true,
    created_at: 1,
  };

  beforeEach(() => {
    fetchMock.mockImplementation(async (url: string) => {
      if (String(url).startsWith("/v1/agents")) {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          json: async () => ({ data: [catalogRow], has_more: false }),
        } as unknown as Response;
      }
      throw new Error(`unexpected fetch ${String(url)}`);
    });
  });

  it("falls back to the agent catalog without an error when the session list fails", async () => {
    sidebar.mine = {
      data: undefined,
      error: new Error("504 Gateway Timeout"),
      isError: true,
    };

    const { result } = renderHook(() => useAgents(), { wrapper });

    await waitFor(() => expect(result.current.data?.map((a) => a.id)).toEqual(["ag_builtin"]));
    expect(result.current.error).toBeNull();
  });

  it("keeps the session-derived agents when the session list loads", async () => {
    sidebar.mine = {
      data: {
        pages: [
          {
            data: [{ id: "conv_1", agent_id: "ag_custom", agent_name: "custom", created_at: 1 }],
          },
        ],
      },
      error: null,
      isError: false,
    };

    const { result } = renderHook(() => useAgents(), { wrapper });

    expect(result.current.data?.map((a) => a.id)).toEqual(["ag_custom"]);
    expect(result.current.error).toBeNull();
    expect(fetchMock.mock.calls.map(([url]) => String(url))).not.toContain("/v1/agents");
  });
});
