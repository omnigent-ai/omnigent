// A created Factory project opens its Lead from the sidebar.
import { cleanup, fireEvent, screen } from "@testing-library/react";
import { useLocation } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type { CreatedProject } from "./NewProjectButton";
import { conversationPage } from "@/test/sidebarMockHelpers";
import { renderSidebar } from "@/test/sidebarTestHelpers";
import { PROJECT_KANBAN_BOARD_STORAGE_KEY } from "@/lib/projectKanbanPreferences";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return { ...conversationHooksMock(), useProjects: () => ({ data: [] }) };
});
vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));
// The dialog's own flow has its tests; this stands in for a finished creation.
vi.mock("./NewProjectButton", () => ({
  NewProjectButton: ({
    onCreated,
  }: {
    onCreated: (name: string, created: CreatedProject) => void;
  }) => (
    <>
      <button
        type="button"
        onClick={() =>
          onCreated("庭園 🌿".repeat(20), {
            id: "p_garden",
            factory: true,
            leadSessionId: "conv_lead",
          })
        }
      >
        Create with a Lead
      </button>
      <button type="button" onClick={() => onCreated("Garden", { id: "p_garden", factory: true })}>
        Create a Factory project
      </button>
      <button type="button" onClick={() => onCreated("Garden", { id: "p_garden", factory: false })}>
        Create a project
      </button>
    </>
  ),
}));

import { useConversations } from "@/hooks/useConversations";

function Location() {
  const location = useLocation();
  return <span data-testid="location">{`${location.pathname}${location.search}`}</span>;
}

afterEach(() => {
  cleanup();
  localStorage.clear();
});

it.each([
  ["opens the Lead chat", "Create with a Lead", "/c/conv_lead"],
  [
    "opens a Factory project's page, asking for its Lead's chat,",
    "Create a Factory project",
    "/projects/Garden?projectId=p_garden&lead=open",
  ],
  // Without Factory, creating a project only expands it, as before.
  ["stays on the current page for a project without Factory", "Create a project", "/c/conv_a"],
])("%s once it's created", (_case, button, page) => {
  vi.mocked(useConversations).mockImplementation(() => conversationPage([]));
  renderSidebar({ route: "/c/conv_a", features: { project_kanban: true }, children: <Location /> });
  fireEvent.click(screen.getByRole("button", { name: button }));
  expect(screen.getByTestId("location").textContent).toBe(page);
});

it("only expands a created project when project pages are turned off", () => {
  vi.mocked(useConversations).mockImplementation(() => conversationPage([]));
  localStorage.setItem(PROJECT_KANBAN_BOARD_STORAGE_KEY, "false");
  renderSidebar({ route: "/c/conv_a", features: { project_kanban: true }, children: <Location /> });
  fireEvent.click(screen.getByRole("button", { name: "Create a Factory project" }));
  expect(screen.getByTestId("location").textContent).toBe("/c/conv_a");
});
