import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type * as RunnerHealthProviderModule from "@/hooks/RunnerHealthProvider";
import type { Conversation } from "@/hooks/useConversations";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import { SessionActionsProvider } from "@/shell/useSessionActions";
import { KanbanCardMenu } from "./ProjectKanbanBoard";

const mocks = vi.hoisted(() => ({ resume: vi.fn(), hostOnline: true }));
vi.mock("@/hooks/RunnerHealthProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof RunnerHealthProviderModule>()),
  useSessionRunnerOnline: () => false,
  useSessionHostOnline: () => mocks.hostOnline,
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  retrySession: mocks.resume,
}));
vi.mock("@/hooks/useSessionActionRestrictions", () => ({
  useSessionActionRestrictions: () => ({}),
}));

const session: Conversation = {
  id: "conv_card",
  object: "conversation",
  title: "Card session",
  created_at: 1,
  updated_at: 1,
  labels: {},
  permission_level: null,
  host_id: "host_1",
  runner_id: "runner_1",
  status: "idle",
};
afterEach(() => {
  cleanup();
  mocks.resume.mockReset();
  mocks.hostOnline = true;
});

it.each([true, false])("resumes the board card only if the host is online: %s", async (online) => {
  mocks.hostOnline = online;
  if (online) mocks.resume.mockResolvedValueOnce({ queued: false, recovered: true });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <MemoryRouter>
          <TooltipProvider>
            <SessionActionsProvider>
              <KanbanCardMenu
                card={{
                  conversation: session,
                  members: [session],
                  column: "Done",
                  attentionMembers: [],
                }}
                projectName="Example"
                alwaysShown
              />
            </SessionActionsProvider>
          </TooltipProvider>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  fireEvent.pointerDown(screen.getByTestId("kanban-card-actions"), { button: 0 });
  const item = screen.queryByTestId("resume-conversation");
  if (!online) {
    expect(item).toBeNull();
    return;
  }
  fireEvent.click(item!);
  await waitFor(() => expect(mocks.resume).toHaveBeenCalledExactlyOnceWith("conv_card"));
});
