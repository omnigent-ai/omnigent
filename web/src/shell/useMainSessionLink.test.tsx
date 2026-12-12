// Guards where the sidebar logo goes: the Main page where the server offers Main, and New
// session where it doesn't or the answering server doesn't know Main.
import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";

import { useMainSessionLink } from "./useMainSessionLink";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

function wrapper(features: Record<string, boolean>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 1 } } });
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features }}>
        {children}
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
}

describe("useMainSessionLink", () => {
  afterEach(() => vi.mocked(authenticatedFetch).mockReset());

  it("leaves the logo on New session where the server doesn't offer Main", () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(Response.json({ session_id: null }));
    const { result } = renderHook(() => useMainSessionLink(), { wrapper: wrapper({}) });

    expect(result.current).toBeNull();
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("opens the Main page, and New session once the answering server doesn't know Main", async () => {
    let supported = true;
    vi.mocked(authenticatedFetch).mockImplementation(async () =>
      supported ? Response.json({ session_id: "conv_main" }) : Response.json({}, { status: 404 }),
    );
    const { result } = renderHook(
      () => ({ link: useMainSessionLink(), client: useQueryClient() }),
      { wrapper: wrapper({ main_session: true }) },
    );
    // The page reads the Main session afresh; the logo doesn't trust a cached one.
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalled());
    expect(result.current.link).toEqual({ to: "/main" });

    // The next read reaches an older server.
    supported = false;
    await act(async () => {
      await result.current.client.refetchQueries({ queryKey: ["main-session"] });
    });
    await waitFor(() => expect(result.current.link).toBeNull());
  });
});
