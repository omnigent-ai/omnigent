// The header's task preview with its real task reads: only the header placement asks the server
// for anything, so a header without floating panes sends no request of its own.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";

import { HeaderTasksPreview } from "./HeaderTasksPreview";

const layout = vi.hoisted(() => ({ floating: false, mobileHeader: false }));

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => ({}) }));
vi.mock("./useFloatingPanes", () => ({ useFloatingPanesShown: () => layout.floating }));
vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => layout.mobileHeader,
}));

function renderPreview() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <HeaderTasksPreview conversationId="conv_header_tasks" />
    </QueryClientProvider>,
  );
}

// Gives any query a turn to start before checking that none did.
const settle = () =>
  new Promise<void>((resolve) => {
    setTimeout(resolve, 0);
  });

const requested = () => vi.mocked(authenticatedFetch).mock.calls.map(([input]) => String(input));

beforeEach(() => {
  vi.mocked(authenticatedFetch).mockImplementation(
    async () => new Response(JSON.stringify({ data: [], has_more: false })),
  );
});

afterEach(() => {
  cleanup();
  vi.mocked(authenticatedFetch).mockReset();
  layout.floating = false;
  layout.mobileHeader = false;
});

describe("HeaderTasksPreview requests", () => {
  it("sends no request without floating panes", async () => {
    const { container } = renderPreview();
    expect(container.firstChild).toBeNull();
    await settle();
    expect(requested()).toEqual([]);
  });

  it("sends no request where the header has its mobile layout", async () => {
    layout.floating = true;
    layout.mobileHeader = true;
    renderPreview();
    await settle();
    expect(requested()).toEqual([]);
  });

  it("reads the session's child sessions once the header shows the preview", async () => {
    layout.floating = true;
    renderPreview();
    await waitFor(() =>
      expect(requested()).toContain("/v1/sessions/conv_header_tasks/child_sessions"),
    );
  });
});
