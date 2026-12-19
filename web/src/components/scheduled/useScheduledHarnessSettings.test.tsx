// A host that is still checking its models reads as loading in the automation settings, not as a failure.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { useState, type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useScheduledHarnessSettings } from "@/components/scheduled/useScheduledHarnessSettings";
import { type HostModelCatalogUnavailable, useHostModelOptions, type Host } from "@/hooks/useHosts";
import { testAgent } from "@/test/agentFixtures";

const fetchMock = vi.fn();

function mockResponse(body: unknown): Response {
  return {
    ok: true,
    status: 200,
    statusText: "OK",
    json: async () => body,
    clone: () => mockResponse(body),
  } as unknown as Response;
}

const wrapper = function QueryWrapper({ children }: { children: ReactNode }) {
  const [client] = useState(
    () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  );
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
};

const CODEX = testAgent("ag_codex_native", "codex-native-ui", {
  display_name: "Codex",
  harness: "codex-native",
});
const HOST = { host_id: "host_1", name: "laptop", owner: "me", status: "online" } as Host;

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it("says models are loading, not that they failed, while the host is still checking", async () => {
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  vi.useFakeTimers({ shouldAdvanceTime: true });
  fetchMock
    .mockResolvedValueOnce(
      mockResponse({
        models: [],
        routable_models: [],
        status: "pending",
        reason: "probe_pending",
        retry_after_s: 5,
        error: "Still checking which Codex models this host can use.",
      }),
    )
    .mockResolvedValue(
      mockResponse({ models: [{ id: "gpt-5", displayName: "GPT-5" }], status: "ready" }),
    );
  const { result } = renderHook(
    () => ({
      settings: useScheduledHarnessSettings(CODEX, HOST, false, "", true),
      // Observes the same lookup, to see the host's "still checking" answer arrive.
      lookup: useHostModelOptions("host_1", "codex-native"),
    }),
    { wrapper },
  );

  await waitFor(() =>
    expect((result.current.lookup.error as HostModelCatalogUnavailable)?.status).toBe("pending"),
  );
  expect(result.current.settings.catalogMessage).toBe("Loading models…");

  await act(async () => vi.advanceTimersByTimeAsync(5_000));
  await waitFor(() => expect(result.current.settings.models.map((m) => m.id)).toEqual(["gpt-5"]));
  expect(result.current.settings.catalogMessage).toBeNull();
});
