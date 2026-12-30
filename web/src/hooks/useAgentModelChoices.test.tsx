import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { useProjectAgentModelChoices } from "./useAgentModelChoices";

const agent = {
  id: "ag_claude",
  name: "claude-native-ui",
  harness: "claude-native",
} as AvailableAgent;

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each([
  { catalog: "bound", capability: { inference_models: true }, configured: true },
  { catalog: "default", capability: { default_models: true }, configured: false },
])(
  "keeps a $catalog sandbox catalog through a failed refresh, but not once unsupported",
  async ({ capability, configured }) => {
    const reply = (status: string, models: { id: string }[]) =>
      Response.json({ configured, status, models });
    const fetch = vi.fn(async () => reply("ready", [{ id: "sample" }]));
    vi.stubGlobal("fetch", fetch);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider
          info={{ ...FALLBACK_SERVER_INFO, sandbox_provider_capabilities: { modal: capability } }}
        >
          {children}
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
    const { result } = renderHook(() => useProjectAgentModelChoices(agent, null, "modal", false), {
      wrapper,
    });
    await waitFor(() => expect(result.current.resolveModelId("sample")).toBe("sample"));
    const refresh = () =>
      act(async () => {
        await client.invalidateQueries({ queryKey: ["sandbox-model-options"] });
        // React Query notifies the hook on a later task.
        await new Promise((resolve) => {
          setTimeout(resolve);
        });
      });

    fetch.mockImplementation(async () => new Response("{}", { status: 503 }));
    await refresh();
    expect(
      client.getQueryCache().findAll({ queryKey: ["sandbox-model-options"] })[0].state.status,
    ).toBe("error");
    expect(result.current.resolveModelId("sample")).toBe("sample");
    expect(result.current.unavailable).toBe(false);

    fetch.mockImplementation(async () => reply("unsupported", []));
    await refresh();
    await waitFor(() => expect(result.current.unsupported).toBe(true));
    expect(result.current.resolveModelId("sample")).toBeUndefined();
  },
);
