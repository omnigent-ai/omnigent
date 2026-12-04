import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { usePushPrefix } from "./TicketShipBlocker";

afterEach(() => vi.unstubAllGlobals());

it("stops asking for a push-prefix report the server doesn't have", async () => {
  const unavailable = "The landing checkout `/app` isn't a worktree of this server's repository";
  const body = JSON.stringify({ error: { code: "conflict", message: unavailable } });
  const fetchMock = vi.fn(async () => new Response(body, { status: 409 }));
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(() => usePushPrefix("p1"), { wrapper });
  await waitFor(() => expect(result.current).toBeNull());
  // The board's refreshes invalidate every project-tickets query; this one stays put.
  await client.invalidateQueries({ queryKey: ["project-tickets", "p1"] });
  expect(fetchMock).toHaveBeenCalledOnce();
});
