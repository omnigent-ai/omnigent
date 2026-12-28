// The open session always has a sidebar row: opening one from search reveals it
// even when it is archived or older than the loaded list pages.
import { Suspense } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { TooltipProvider } from "@/components/ui/tooltip";
import * as identity from "@/lib/identity";
import { writeSidebarOwnerFilter } from "@/lib/sessionFilterPreferences";
import { sidebarConfig, type SidebarConfig } from "@/lib/sidebarConfig";
import { EXPANDED_PROJECT_SECTIONS_STORAGE_KEY } from "@/shell/sidebarNav";
import { conversation, conversationPage } from "@/test/sidebarMockHelpers";
import { rememberOpenSessionRow } from "@/hooks/useOpenSessionRow";
import { PINNED_LABEL_KEY } from "@/lib/sessionListCache";

const mocks = vi.hoisted(() => ({
  archive: { mutate: vi.fn() },
  projects: [] as { id: string; name: string }[],
}));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useArchiveConversation: () => mocks.archive,
    useProjects: () => ({ data: mocks.projects }),
  };
});

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));
// A multi-user server, so the Shared filter is offered.
vi.mock("@/lib/serverOrigin", () => ({ isCurrentServerLocal: () => false }));

import { type Conversation, useConversations } from "@/hooks/useConversations";
import { Sidebar } from "./Sidebar";

// While true, the list hook reports its first page as still loading.
let listLoading = false;

/** Suspends once the route leaves `openId`, leaving the navigation pending. */
function HoldNavigation({ openId }: { openId: string }) {
  if (useParams().conversationId !== openId) throw new Promise(() => {});
  return null;
}

const LOADED = [
  conversation("conv_recent", { title: "Recent work", updated_at: 300 }),
  conversation("conv_middle", { title: "Middle work", updated_at: 200 }),
];

/**
 * Render the sidebar on `/c/<openId>` with the given loaded list. `pickedRow`
 * is the search row the command palette kept when the session was opened from
 * it. `sharedWithMore`, when given, is the shared scope's first page with more to load.
 * `holdNavigation` keeps a navigation away from the open session pending.
 */
function renderOpenSession(
  openId: string,
  loaded: Conversation[],
  pickedRow: Conversation | null,
  {
    config = sidebarConfig,
    sharedWithMore,
    childId,
    holdNavigation = false,
  }: {
    config?: SidebarConfig;
    sharedWithMore?: Conversation[];
    childId?: string;
    holdNavigation?: boolean;
  } = {},
) {
  vi.mocked(useConversations).mockImplementation((...args) =>
    listLoading
      ? ({ ...conversationPage([]), data: undefined, isLoading: true } as unknown as ReturnType<
          typeof useConversations
        >)
      : sharedWithMore && args[4] === "shared"
        ? ({ ...conversationPage(sharedWithMore), hasNextPage: true } as ReturnType<
            typeof useConversations
          >)
        : conversationPage(loaded),
  );
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // A top-level session: the root walk resolves to the open session itself.
  queryClient.setQueryData(["session", openId], { id: openId, parentSessionId: null });
  // A child route resolves to the open session as its root.
  if (childId)
    queryClient.setQueryData(["session", childId], { id: childId, parentSessionId: openId });
  if (pickedRow) rememberOpenSessionRow(queryClient, pickedRow);
  const tree = () => (
    <QueryClientProvider client={queryClient}>
      <SidebarDataProvider config={config}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[`/c/${childId ?? openId}`]}>
            <Suspense fallback={null}>
              <Routes>
                <Route
                  path="/c/:conversationId"
                  element={
                    <>
                      <Sidebar open onClose={vi.fn()} />
                      {holdNavigation && <HoldNavigation openId={childId ?? openId} />}
                    </>
                  }
                />
              </Routes>
            </Suspense>
          </MemoryRouter>
        </TooltipProvider>
      </SidebarDataProvider>
    </QueryClientProvider>
  );
  const view = render(tree());
  return Object.assign(view, { rerenderTree: () => view.rerender(tree()) });
}

const scrollIntoView = vi.fn();

/** The rows the sidebar scrolled into view, by their link text. */
function scrolledRowTexts() {
  return scrollIntoView.mock.contexts.map((row) => (row as HTMLElement).textContent);
}

/** Wait for the open session's row, and check it is the one scrolled into view. */
async function findOpenRow(title: RegExp) {
  const link = await screen.findByRole("link", { name: title });
  await waitFor(() => expect(scrolledRowTexts().some((text) => title.test(text ?? ""))).toBe(true));
  return link;
}

function sessionsSection() {
  return screen.getByText("Sessions", { selector: "h2, button, span" }).closest("section")!;
}

beforeEach(() => {
  mocks.archive.mutate.mockReset();
  mocks.projects = [];
  listLoading = false;
  scrollIntoView.mockReset();
  vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(scrollIntoView);
  // jsdom has no layout: place every element below the viewport, so the open
  // session's row is offscreen when it mounts and gets scrolled into view.
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(
    new DOMRect(0, 2000, 300, 40),
  );
  // Search rows carry their owner; the viewer owns the "me" rows.
  vi.spyOn(identity, "getCurrentUserId").mockReturnValue("me");
});

afterEach(() => {
  vi.restoreAllMocks();
  cleanup();
  localStorage.clear();
});

describe("Sidebar open session reveal", () => {
  it("lists an archived open session on the default view with its Unarchive button", async () => {
    const archived = conversation("conv_archived", {
      title: "Archived work",
      archived: true,
      owner: "me",
      updated_at: 250,
    });
    renderOpenSession("conv_archived", LOADED, archived);

    await findOpenRow(/Archived work/);
    // Sorted into place among the live rows.
    const titles = within(sessionsSection())
      .getAllByRole("link")
      .map((link) => link.textContent);
    const position = (title: string) => titles.findIndex((t) => t?.includes(title));
    expect(position("Recent work")).toBeLessThan(position("Archived work"));
    expect(position("Archived work")).toBeLessThan(position("Middle work"));

    const unarchive = screen.getByRole("button", { name: "Unarchive conversation" });
    fireEvent.click(unarchive);
    expect(mocks.archive.mutate).toHaveBeenCalledWith({ id: "conv_archived", archived: false });
  });

  it.each([
    { filter: "mine", expanded: false, pinned: false },
    { filter: "mine", expanded: true, pinned: false },
    { filter: "all", expanded: false, pinned: false },
    // Archiving drops only the archiver's pin, so a session another user archived keeps the owner's.
    { filter: "mine", expanded: false, pinned: true },
  ] as const)(
    "lists an archived filed session under its project folder ($filter, expanded: $expanded, pinned: $pinned)",
    async ({ filter, expanded, pinned }) => {
      mocks.projects = [{ id: "proj_1", name: "Customer X" }];
      writeSidebarOwnerFilter(filter);
      if (expanded)
        localStorage.setItem(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, JSON.stringify(["Customer X"]));
      const live = conversation("conv_filed", {
        title: "Live filed work",
        owner: "me",
        project_id: "proj_1",
      });
      const archived = conversation("conv_archived", {
        title: "Archived filed work",
        archived: true,
        owner: "me",
        project_id: "proj_1",
        labels: pinned ? { [PINNED_LABEL_KEY]: "1" } : {},
      });
      renderOpenSession("conv_archived", [...LOADED, live], archived);

      const row = await findOpenRow(/Archived filed work/);
      const header = screen.getByRole("button", { name: /^Customer X/ });
      expect(header).toHaveAttribute("aria-expanded", String(expanded));
      const folder = header.closest("section")!;
      expect(folder).toContainElement(row);
      expect(sessionsSection()).not.toContainElement(row);
      // A collapsed folder holds only the open session; an expanded one lists its live rows too.
      expect(within(folder).queryByRole("link", { name: /Live filed work/ }) !== null).toBe(
        expanded,
      );

      fireEvent.click(
        within(row.closest("li")!).getByRole("button", { name: "Unarchive conversation" }),
      );
      expect(mocks.archive.mutate).toHaveBeenCalledWith({ id: "conv_archived", archived: false });
    },
  );

  it("keeps an archived filed session in its expanded folder until a clicked row's navigation lands", async () => {
    mocks.projects = [{ id: "proj_1", name: "Customer X" }];
    localStorage.setItem(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, JSON.stringify(["Customer X"]));
    const archived = conversation("conv_archived", {
      title: "Archived filed work",
      archived: true,
      owner: "me",
      project_id: "proj_1",
    });
    renderOpenSession("conv_archived", LOADED, archived, { holdNavigation: true });
    await findOpenRow(/Archived filed work/);

    // The clicked row is marked active before the route changes.
    fireEvent.click(screen.getByRole("link", { name: /Recent work/ }));
    const folder = screen.getByRole("button", { name: /^Customer X/ }).closest("section")!;
    expect(folder).toContainElement(screen.getByRole("link", { name: /Archived filed work/ }));
  });

  it("does not list other archived sessions on the default view", async () => {
    const other = conversation("conv_other", { title: "Other archived", archived: true });
    renderOpenSession("conv_recent", [...LOADED, other], null);

    expect(await screen.findByRole("link", { name: /Recent work/ })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Other archived/ })).toBeNull();
  });

  it("reveals a live session older than the loaded pages", async () => {
    const older = conversation("conv_older", { title: "Older work", owner: "me", updated_at: 50 });
    renderOpenSession("conv_older", LOADED, older);

    const row = await findOpenRow(/Older work/);
    expect(sessionsSection()).toContainElement(row);
    expect(screen.queryByRole("button", { name: "Unarchive conversation" })).toBeNull();
  });

  it("adds the open session's row only once the first list page has loaded", async () => {
    const older = conversation("conv_older", { title: "Older work", owner: "me", updated_at: 50 });
    listLoading = true;
    const view = renderOpenSession("conv_older", LOADED, older);

    expect(await screen.findByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Older work/ })).toBeNull();

    listLoading = false;
    view.rerenderTree();
    const row = await findOpenRow(/Older work/);
    expect(sessionsSection()).toContainElement(row);
  });

  it.each([
    { route: "its own route", childId: undefined },
    { route: "a child route", childId: "conv_child" },
  ])(
    "holds an older session filed only by project id under its folder, on $route",
    async ({ childId }) => {
      mocks.projects = [{ id: "proj_1", name: "Customer X" }];
      const older = conversation("conv_older", {
        title: "Older filed work",
        owner: "me",
        project_id: "proj_1",
      });
      renderOpenSession("conv_older", LOADED, older, { childId });

      // The folder stays collapsed and lists the open session as its held row.
      const row = await findOpenRow(/Older filed work/);
      expect(screen.getByRole("button", { name: /^Customer X/ })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(screen.getByText("Customer X").closest("section")).toContainElement(row);
    },
  );

  it("lists an archived open session that a loaded page already carries", async () => {
    const archived = conversation("conv_archived", {
      title: "Archived listed work",
      archived: true,
      owner: "me",
    });
    renderOpenSession("conv_archived", [...LOADED, archived], null);

    const row = await findOpenRow(/Archived listed work/);
    expect(sessionsSection()).toContainElement(row);
    expect(screen.getByRole("button", { name: "Unarchive conversation" })).toBeInTheDocument();
  });

  it("reveals an own session that the All view cuts at the shared scope's cursor", async () => {
    const older = conversation("conv_older", {
      title: "Older own work",
      owner: "me",
      updated_at: 50,
    });
    // My sessions loaded it, but All lists only rows above shared's unloaded tail.
    // The picked row stands in for the Mine cache, which the mocked list hook doesn't write.
    const shared = conversation("conv_shared", { owner: "teammate", updated_at: 150 });
    writeSidebarOwnerFilter("all");
    renderOpenSession("conv_older", [...LOADED, older], older, { sharedWithMore: [shared] });

    const row = await findOpenRow(/Older own work/);
    expect(sessionsSection()).toContainElement(row);
  });

  it.each(["all", "shared"] as const)(
    "lists a shared archived session opened from the palette on %s, without Unarchive",
    async (filter) => {
      const sharedArchived = conversation("conv_shared", {
        title: "Teammate retro",
        archived: true,
        owner: "teammate",
        permission_level: 1,
      });
      writeSidebarOwnerFilter(filter);
      renderOpenSession("conv_shared", LOADED, sharedArchived);

      await findOpenRow(/Teammate retro/);
      expect(screen.queryByRole("button", { name: "Unarchive conversation" })).toBeNull();
    },
  );

  it("extends a capped list display to the open session", async () => {
    const many = Array.from({ length: 6 }, (_, index) =>
      conversation(`conv_${index}`, { title: `Session ${index}`, updated_at: 100 - index }),
    );
    renderOpenSession("conv_5", many, null, {
      config: { ...sidebarConfig, displayPageSize: 2 },
    });

    // Two rows per page would otherwise leave the sixth hidden.
    await findOpenRow(/Session 5/);
  });
});
