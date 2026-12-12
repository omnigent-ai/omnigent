// Guards where the sidebar logo goes: Main's setup page or session where the server offers Main,
// New session otherwise, and back to setup once Main is archived.
import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useArchiveConversation } from "@/hooks/useConversations";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";

import { useMainSessionLink } from "./useMainSessionLink";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

/** Answers the client's requests the way the server would, from `mainSessionId`. */
function serve(answer: { mainSession: () => Response }) {
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = String(input);
    if (url.endsWith("/v1/main-session")) return answer.mainSession();
    if (init?.method === "PATCH" && url.includes("/v1/sessions/")) {
      return Response.json({ id: "conv_main", updated_at: 1 });
    }
    return Response.json({ data: [] });
  });
}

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
    serve({ mainSession: () => Response.json({ session_id: null }) });
    const { result } = renderHook(() => useMainSessionLink(), { wrapper: wrapper({}) });

    expect(result.current).toBeNull();
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("returns the logo to New session when the answering server doesn't know Main", async () => {
    let supported = true;
    serve({
      mainSession: () =>
        supported ? Response.json({ session_id: "conv_main" }) : Response.json({}, { status: 404 }),
    });
    const { result } = renderHook(
      () => ({ link: useMainSessionLink(), client: useQueryClient() }),
      { wrapper: wrapper({ main_session: true }) },
    );
    await waitFor(() => expect(result.current.link).toEqual({ to: "/c/conv_main" }));

    // The next read reaches an older server.
    supported = false;
    await act(async () => {
      await result.current.client.refetchQueries({ queryKey: ["main-session"] });
    });
    await waitFor(() => expect(result.current.link).toBeNull());
  });

  it("opens the setup page, then the Main session, and setup again once it's archived", async () => {
    let mainSessionId: string | null = null;
    let failing = false;
    serve({
      mainSession: () =>
        failing ? Response.json({}, { status: 500 }) : Response.json({ session_id: mainSessionId }),
    });
    const { result: link } = renderHook(() => useMainSessionLink(), {
      wrapper: wrapper({ main_session: true }),
    });
    await waitFor(() => expect(link.current).toEqual({ to: "/main" }));

    // Another client made it; the next read finds it.
    mainSessionId = "conv_main";
    const { result: archive } = renderHook(
      () => ({ archive: useArchiveConversation(), link: useMainSessionLink() }),
      { wrapper: wrapper({ main_session: true }) },
    );
    await waitFor(() => expect(archive.current.link).toEqual({ to: "/c/conv_main" }));

    // Archiving it drops it at once, even when the read that follows fails.
    failing = true;
    await act(async () => {
      await archive.current.archive.mutateAsync({ id: "conv_main", archived: true });
    });
    // The read fails, and the logo falls back to New session rather than the archived session.
    await waitFor(() => expect(archive.current.link).toBeNull());

    // Once reads work again, it opens the setup page.
    failing = false;
    mainSessionId = null;
    await act(async () => {
      await archive.current.archive.mutateAsync({ id: "conv_main", archived: false });
    });
    await waitFor(() => expect(archive.current.link).toEqual({ to: "/main" }));
  });
});
