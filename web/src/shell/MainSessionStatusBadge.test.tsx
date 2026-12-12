// Guards the Main session's state beside the sidebar logo: shown as its row shows it, and
// hidden while it's idle, archived, not loaded, or Main isn't offered.
import { cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { Conversation } from "@/hooks/useConversations";
import { useMainSession } from "@/hooks/useMainSession";

import { MainSessionStatusBadge } from "./MainSessionStatusBadge";

let rows: Conversation[] = [];
vi.mock("@/hooks/useMainSession", () => ({ useMainSession: vi.fn() }));
vi.mock("@/hooks/useSidebarData", async () => ({
  ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(() => ({
    pages: [{ data: rows }],
  })),
}));

function mainSession(sessionId: string | null | undefined) {
  vi.mocked(useMainSession).mockReturnValue({
    available: sessionId !== undefined,
    state: sessionId === undefined ? undefined : { session_id: sessionId },
  } as unknown as ReturnType<typeof useMainSession>);
}

function row(overrides: Partial<Conversation>): Conversation {
  return {
    id: "conv_main",
    title: "Main",
    status: "idle",
    archived: false,
    created_at: 1,
    updated_at: 1,
    labels: {},
    ...overrides,
  } as Conversation;
}

function renderBadge() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TooltipProvider>
        <MemoryRouter>
          <MainSessionStatusBadge />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

describe("MainSessionStatusBadge", () => {
  afterEach(cleanup);

  it("shows the Main session's running state", () => {
    mainSession("conv_main");
    rows = [row({ status: "running" })];
    renderBadge();

    expect(screen.getByTestId("session-state-badge")).toHaveAttribute("data-state", "running");
  });

  it.each([
    ["an idle, read session", "conv_main", [row({})]],
    ["an archived one", "conv_main", [row({ status: "running", archived: true })]],
    ["one that isn't loaded", "conv_main", []],
    ["no Main session", null, [row({ status: "running" })]],
    ["Main not offered", undefined, [row({ status: "running" })]],
  ] as const)("shows nothing for %s", (_label, sessionId, loaded) => {
    mainSession(sessionId);
    rows = [...loaded];
    renderBadge();

    expect(screen.queryByTestId("main-session-status")).toBeNull();
  });
});
