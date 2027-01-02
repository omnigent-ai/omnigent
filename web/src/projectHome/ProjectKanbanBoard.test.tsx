import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { Conversation } from "@/hooks/useConversations";
import {
  isExplicitlyUnread,
  resetReadStateForTests,
  seedReadState,
} from "@/hooks/useUnseenConversations";
import type * as LastAssistantText from "@/lib/lastAssistantText";
import {
  readProjectKanbanPlacements,
  writeProjectKanbanNestedCards,
  writeProjectKanbanPlacements,
} from "@/lib/projectKanbanPreferences";
import { ProjectKanbanBoard } from "./ProjectKanbanBoard";

vi.mock("@/lib/lastAssistantText", async (importOriginal) => ({
  ...(await importOriginal<typeof LastAssistantText>()),
  fetchPreviousAssistantMessage: vi.fn(async () => null),
}));

afterEach(() => {
  cleanup();
  writeProjectKanbanNestedCards(false);
  writeProjectKanbanPlacements({});
  resetReadStateForTests();
  vi.unstubAllGlobals();
});

const family = { id: "family", representative_id: "head", pinned: false };
const session = (id: string, title: string, status: Conversation["status"]) =>
  ({
    id,
    title,
    status,
    created_at: 1,
    updated_at: 1,
    project_id: "project",
    family,
  }) as Conversation;

/** The board with its project and sessions already in the query cache, so nothing is fetched. */
function renderBoard() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  queryClient.setQueryData(["projects"], [{ id: "project", name: "Review PRs" }]);
  queryClient.setQueryData(["project-sessions", "Review PRs", "updated_at", false], {
    pages: [
      {
        data: [
          session("head", "Review open PRs", "idle"),
          session("failed", "Review PR 101", "failed"),
          session("running", "Review PR 102", "running"),
        ],
        has_more: false,
      },
    ],
    pageParams: [undefined],
  });
  queryClient.setQueryData(["hosts", { includeSandbox: true }], []);
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <TooltipProvider>
          <ProjectKanbanBoard projectName="Review PRs" />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// Each card's title, the first line of its body.
const titlesIn = (column: string) =>
  within(screen.getByTestId(`kanban-column-${column}`))
    .queryAllByTestId("kanban-card")
    .map((card) => card.querySelector("span.font-medium")?.textContent);

describe("ProjectKanbanBoard", () => {
  it("regroups a mounted board when the nested-cards switch changes", () => {
    renderBoard();
    expect(titlesIn("Needs attention")).toEqual(["Review open PRs"]);
    expect(titlesIn("Working")).toEqual([]);

    act(() => writeProjectKanbanNestedCards(true));
    expect(titlesIn("Needs attention")).toEqual(["Review PR 101"]);
    expect(titlesIn("Working")).toEqual(["Review PR 102"]);
    expect(titlesIn("Done")).toEqual(["Review open PRs"]);

    act(() => writeProjectKanbanNestedCards(false));
    expect(titlesIn("Needs attention")).toEqual(["Review open PRs"]);
    expect(titlesIn("Done")).toEqual([]);
  });

  it("moves a failed session to Done from its card menu, and back", async () => {
    const user = userEvent.setup();
    writeProjectKanbanNestedCards(true);
    renderBoard();
    expect(titlesIn("Needs attention")).toEqual(["Review PR 101"]);

    await user.click(screen.getByRole("button", { name: "Actions for Review PR 101" }));
    await user.click(await screen.findByTestId("kanban-card-move-to"));
    // A card's own lane isn't offered.
    expect(screen.queryByTestId("kanban-card-move-to-Needs attention")).toBeNull();
    // jsdom's pointer leaving the submenu trigger would close it before a full user click lands.
    fireEvent.click(await screen.findByTestId("kanban-card-move-to-Done"));

    expect(titlesIn("Needs attention")).toEqual([]);
    expect(titlesIn("Done")).toEqual(["Review open PRs", "Review PR 101"]);
    expect(readProjectKanbanPlacements().failed?.lane).toBe("Done");

    await user.click(screen.getByRole("button", { name: "Actions for Review PR 101" }));
    await user.click(await screen.findByTestId("kanban-card-move-to"));
    fireEvent.click(await screen.findByTestId("kanban-card-move-to-Needs attention"));
    expect(titlesIn("Needs attention")).toEqual(["Review PR 101"]);
    expect(readProjectKanbanPlacements()).toEqual({});
  });

  it("clears a running session's unread flag when it moves from Unread to Done", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 200 })),
    );
    const user = userEvent.setup();
    writeProjectKanbanNestedCards(true);
    renderBoard();
    const moveRunningCardTo = async (lane: string) => {
      await user.click(screen.getByRole("button", { name: "Actions for Review PR 102" }));
      await user.click(await screen.findByTestId("kanban-card-move-to"));
      fireEvent.click(await screen.findByTestId(`kanban-card-move-to-${lane}`));
    };

    await moveRunningCardTo("Unread");
    expect(titlesIn("Unread")).toEqual(["Review PR 102"]);
    expect(isExplicitlyUnread("running")).toBe(true);

    await moveRunningCardTo("Done");
    expect(titlesIn("Done")).toEqual(["Review open PRs", "Review PR 102"]);
    expect(isExplicitlyUnread("running")).toBe(false);
  });

  it("returns a card moved out of Unread to its live lane when it is marked read", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 200 })),
    );
    const user = userEvent.setup();
    writeProjectKanbanNestedCards(true);
    seedReadState([{ id: "head", viewer_last_seen: 0 }]);
    renderBoard();
    expect(titlesIn("Unread")).toEqual(["Review open PRs"]);

    await user.click(screen.getByRole("button", { name: "Actions for Review open PRs" }));
    await user.click(await screen.findByTestId("kanban-card-move-to"));
    fireEvent.click(await screen.findByTestId("kanban-card-move-to-Working"));
    expect(titlesIn("Working")).toEqual(["Review open PRs", "Review PR 102"]);

    await user.click(screen.getByRole("button", { name: "Actions for Review open PRs" }));
    await user.click(await screen.findByTestId("mark-read-conversation"));
    expect(titlesIn("Done")).toEqual(["Review open PRs"]);
    expect(readProjectKanbanPlacements()).toEqual({});
  });
});
