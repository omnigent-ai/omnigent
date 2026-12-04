import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { useProjectConfig } from "@/hooks/useConversations";
import { useProjectMandate } from "./ProjectMandateDialog";
import { useProjectRecord } from "./useProjectAgentSession";

afterEach(() => vi.unstubAllGlobals());

it("reads a project's record once for every reader on the board", async () => {
  const project = { id: "p1", name: "Shipping", config: { agent_id: "ag_x" }, mandate: "Ship" };
  const fetchMock = vi.fn(
    async (_input: RequestInfo | URL) => new Response(JSON.stringify(project)),
  );
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(
    () => ({
      record: useProjectRecord("p1"),
      config: useProjectConfig("p1"),
      mandate: useProjectMandate("p1"),
    }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.record.data).toBeDefined());
  // Each reader still gets its own view: config readers see only the config.
  expect(result.current.config.data).toEqual({ agent_id: "ag_x" });
  expect(result.current.mandate.data).toMatchObject({ mandate: "Ship" });
  const projectReads = fetchMock.mock.calls.filter(([url]) => String(url) === "/v1/projects/p1");
  expect(projectReads).toHaveLength(1);
});
