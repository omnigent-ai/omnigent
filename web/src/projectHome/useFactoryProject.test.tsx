import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type * as ConversationsModule from "@/hooks/useConversations";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { getFactorySettings } from "@/lib/factoryApi";
import type * as FactoryApiModule from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { useFactoryProject } from "./useFactoryProject";

vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof ConversationsModule>()),
  useProjects: () => ({
    data: [{ id: "p1", name: "Slack triage" }],
    isPending: false,
    isSuccess: true,
    isError: false,
    error: null,
  }),
}));

vi.mock("@/lib/factoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof FactoryApiModule>()),
  getFactorySettings: vi.fn(),
}));

/** A view that reads the project's Factory settings once it's shown. */
function Board() {
  useFactoryProject("Slack triage");
  return <p>Project home</p>;
}

/** As the project page does: a pending lookup shows a spinner, and the settled page mounts more readers. */
function Page() {
  const factory = useFactoryProject("Slack triage");
  return factory.pending ? <p>Loading</p> : <Board />;
}

describe("useFactoryProject", () => {
  afterEach(cleanup);

  it("reads a 404 as Factory off, with one request and no refetch loop", async () => {
    vi.mocked(getFactorySettings).mockRejectedValue(
      new ApiError("Project not found", 404, "not_found"),
    );
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CapabilitiesProvider
          info={{ ...FALLBACK_SERVER_INFO, factory_available: true, features: { factory: true } }}
        >
          <Page />
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Project home")).toBeInTheDocument();
    // Long enough for a remount loop (one request every few milliseconds here) to show.
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 200);
    });
    expect(screen.getByText("Project home")).toBeInTheDocument();
    expect(getFactorySettings).toHaveBeenCalledTimes(1);
  });
});
