import { conversationPage } from "@/test/sidebarMockHelpers";
import { renderSidebar } from "@/test/sidebarTestHelpers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
// Tests for shift-click range selection in the sidebar's multi-session mode.
// Covers the pure range computation helper and the integrated click behavior.

import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import type { Conversation } from "@/hooks/useConversations";
import type * as IdentityModule from "@/lib/identity";
import { ARIA_MOD_KEY } from "@/components/KeyboardShortcut";
import { useSessionNumberHotkeys } from "@/hooks/useSessionNumberHotkeys";
import type * as SessionNumberHotkeysModule from "@/hooks/useSessionNumberHotkeys";

vi.mock("@/hooks/useSessionNumberHotkeys", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionNumberHotkeysModule>()),
  useSessionNumberHotkeys: vi.fn(),
}));
import { writeProjectFolderCollapse } from "@/lib/projectFolderPaginationPreferences";
import { usePaletteCommandsStore } from "@/store/paletteCommands";

// ── Pure unit tests ─────────────────────────────────────────────────────────
import { computeShiftSelectRange } from "./Sidebar";
import { EXPANDED_PROJECT_SECTIONS_STORAGE_KEY } from "./sidebarNav";

describe("computeShiftSelectRange", () => {
  const ids = ["a", "b", "c", "d", "e"];

  it("selects forward range (anchor before target)", () => {
    expect(computeShiftSelectRange(ids, "b", "d")).toEqual(["b", "c", "d"]);
  });

  it("selects backward range (anchor after target)", () => {
    expect(computeShiftSelectRange(ids, "d", "b")).toEqual(["b", "c", "d"]);
  });

  it("selects single item when anchor equals target", () => {
    expect(computeShiftSelectRange(ids, "c", "c")).toEqual(["c"]);
  });

  it("selects entire list from first to last", () => {
    expect(computeShiftSelectRange(ids, "a", "e")).toEqual(["a", "b", "c", "d", "e"]);
  });

  it("returns null when anchor is not in the list", () => {
    expect(computeShiftSelectRange(ids, "z", "c")).toBeNull();
  });

  it("returns null when target is not in the list", () => {
    expect(computeShiftSelectRange(ids, "b", "z")).toBeNull();
  });

  it("returns null for an empty list", () => {
    expect(computeShiftSelectRange([], "a", "b")).toBeNull();
  });
});

// ── Integration tests ───────────────────────────────────────────────────────

const {
  projectsMock,
  conversationsRef,
  projectSessionsMock,
  bulkArchiveMock,
  bulkMoveMock,
  pinSessionsMock,
} = vi.hoisted(() => ({
  projectsMock: [] as string[],
  conversationsRef: {
    current: [] as { id: string; labels?: Record<string, string>; archived?: boolean }[],
  },
  projectSessionsMock: { current: {} as Record<string, unknown[]> },
  bulkArchiveMock: { mutate: vi.fn() },
  bulkMoveMock: { mutate: vi.fn() },
  pinSessionsMock: vi.fn((_ids: readonly string[]) => Promise.resolve()),
}));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useBulkArchiveConversations: () => ({
      mutate: bulkArchiveMock.mutate,
      isPending: false,
      isError: false,
    }),
    useBulkMoveToProject: () => ({ mutate: bulkMoveMock.mutate, isPending: false, isError: false }),
    usePinSessions: () => pinSessionsMock,
    useProjects: () => ({ data: projectsMock.map((name: string) => ({ id: `p_${name}`, name })) }),
    useProjectSessions: (project: string, enabled: boolean) => {
      const override = projectSessionsMock.current[project];
      const rows = !enabled
        ? []
        : (override ??
          conversationsRef.current.filter(
            (c) => (c.labels?.omni_project ?? null) === project && c.archived !== true,
          ));
      return {
        data: enabled
          ? {
              pages: [{ data: rows, first_id: null, last_id: null, has_more: false }],
              pageParams: [undefined],
            }
          : undefined,
        isLoading: false,
        isError: false,
        error: null,
        fetchNextPage: vi.fn(),
        hasNextPage: false,
        isFetchingNextPage: false,
      };
    },
    fetchProjectSessionIds: vi.fn(() => Promise.resolve([] as string[])),
  };
});

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

// Resolve the viewer to a fixed id so a conversation whose `owner` differs
// reads as "not owned" (drives the mixed-ownership Delete-count assertion).
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => "viewer",
  resolveIdentity: () => Promise.resolve("viewer"),
}));

import { useConversations } from "@/hooks/useConversations";

const useConvMock = vi.mocked(useConversations);

function conv(id: string, partial: Partial<Conversation> = {}): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    agent_name: "Claude Code",
    ...partial,
  };
}

function mockConversations(convs: Conversation[]) {
  conversationsRef.current = convs;
  useConvMock.mockImplementation(() => conversationPage(convs));
}

beforeEach(() => {
  useConvMock.mockReset();
  bulkArchiveMock.mutate.mockReset();
  bulkMoveMock.mutate.mockReset();
  pinSessionsMock.mockClear();
  localStorage.clear();
  projectsMock.length = 0;
  projectSessionsMock.current = {};
});
afterEach(cleanup);

describe("Sidebar shift-click selection", () => {
  it.each([false, true])(
    "excludes collapsed siblings from shortcuts and bulk ranges (project=%s)",
    async (project) => {
      const labels: Record<string, string> = project ? { omni_project: "Alpha" } : {};
      const family = { id: "a", representative_id: "a", pinned: false };
      mockConversations(
        ["a", "b", "c", "x"].map((id, index) =>
          conv(id, { labels, updated_at: 100 - index, ...(id === "x" ? {} : { family }) }),
        ),
      );
      if (project) {
        projectsMock.push("Alpha");
        localStorage.setItem(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, JSON.stringify(["Alpha"]));
      }
      renderSidebar();
      await screen.findByRole("link", { name: "b" });
      fireEvent.click(screen.getByRole("button", { name: "Collapse session family" }));
      expect(screen.queryByRole("link", { name: "b" })).toBeNull();
      expect(screen.queryByRole("link", { name: "c" })).toBeNull();
      expect(vi.mocked(useSessionNumberHotkeys).mock.lastCall?.[0]).toEqual(["a", "x"]);
      expect(screen.getByRole("link", { name: "x" })).toHaveAttribute(
        "aria-keyshortcuts",
        `${ARIA_MOD_KEY}+Alt+2`,
      );

      if (project) {
        fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
          button: 0,
          ctrlKey: false,
        });
        fireEvent.click(await screen.findByTestId("projects-select-sessions"));
      } else {
        fireEvent.click(screen.getByRole("button", { name: "Select sessions" }));
      }
      fireEvent.click(screen.getByRole("link", { name: "a" }));
      fireEvent.click(screen.getByRole("link", { name: "x" }), { shiftKey: true });
      expect(screen.getByText("2 selected")).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("bulk-archive"));
      await waitFor(() => expect(bulkArchiveMock.mutate).toHaveBeenCalledTimes(1));
      expect(bulkArchiveMock.mutate.mock.calls[0][0]).toMatchObject({
        ids: ["a", "x"],
        archived: true,
      });

      fireEvent.click(screen.getByRole("button", { name: "Expand session family" }));
      expect(screen.getByRole("link", { name: "b" })).toBeVisible();
      expect(vi.mocked(useSessionNumberHotkeys).mock.lastCall?.[0]).toEqual(["a", "c", "b", "x"]);
    },
  );

  it("shift-click selects range between anchor and target within Sessions", async () => {
    const sessions = [conv("s1"), conv("s2"), conv("s3"), conv("s4")];
    mockConversations(sessions);
    renderSidebar();

    // Enter selection mode
    const selectBtn = screen.getByRole("button", { name: /select/i });
    fireEvent.click(selectBtn);

    // Click first session (sets anchor)
    const row1 = screen.getByRole("link", { name: "s1" });
    fireEvent.click(row1);

    // Shift-click third session
    const row3 = screen.getByRole("link", { name: "s3" });
    fireEvent.click(row3, { shiftKey: true });

    // s1, s2, s3 should all be selected (bg-primary/5 class)
    await waitFor(() => {
      expect(screen.getByText("3 selected")).toBeInTheDocument();
    });
  });

  it("shift-click does not select project sessions when selecting within Sessions", async () => {
    // Set up project "Alpha" with 2 sessions, plus 3 unfiled chat sessions
    projectsMock.push("Alpha");
    const sessions = [
      conv("p1", { labels: { omni_project: "Alpha" } }),
      conv("p2", { labels: { omni_project: "Alpha" } }),
      conv("c1"),
      conv("c2"),
      conv("c3"),
    ];
    mockConversations(sessions);

    // Expand the Alpha project so its sessions are visible
    localStorage.setItem("omnigent:expanded-project-sections", JSON.stringify(["Alpha"]));

    renderSidebar();

    // Enter selection mode
    const selectBtn = screen.getByRole("button", { name: /select/i });
    fireEvent.click(selectBtn);

    // Click c1 (first chat session, sets anchor)
    const rowC1 = screen.getByRole("link", { name: "c1" });
    fireEvent.click(rowC1);

    // Shift-click c3 (last chat session)
    const rowC3 = screen.getByRole("link", { name: "c3" });
    fireEvent.click(rowC3, { shiftKey: true });

    // Only c1, c2, c3 should be selected — NOT p1, p2
    await waitFor(() => {
      expect(screen.getByText("3 selected")).toBeInTheDocument();
    });
  });

  it("selects sessions within projects (not the flat list) from the Projects kebab", async () => {
    // Project "Alpha" has 3 sessions; the flat list has 2 unfiled chats.
    projectsMock.push("Alpha");
    const sessions = [
      conv("p1", { labels: { omni_project: "Alpha" } }),
      conv("p2", { labels: { omni_project: "Alpha" } }),
      conv("p3", { labels: { omni_project: "Alpha" } }),
      conv("c1"),
      conv("c2"),
    ];
    mockConversations(sessions);
    // Selection mode preserves the current expansion; seed Alpha expanded so
    // its sessions are visible (the kebab no longer auto-expands folders).
    localStorage.setItem("omnigent:expanded-project-sections", JSON.stringify(["Alpha"]));
    renderSidebar();

    // Enter selection mode via the Projects header kebab → project scope.
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByTestId("projects-select-sessions"));

    // Shift-select across the project sessions: p1 anchor → p3 selects p1..p3.
    fireEvent.click(await screen.findByRole("link", { name: "p1" }));
    fireEvent.click(screen.getByRole("link", { name: "p3" }), { shiftKey: true });
    await waitFor(() => {
      expect(screen.getByText("3 selected")).toBeInTheDocument();
    });

    // A flat-list chat is NOT selectable in project scope: clicking it does not
    // grow the selection (it has no checkbox and its link stays a navigation).
    fireEvent.click(screen.getByRole("link", { name: "c1" }), { shiftKey: true });
    expect(screen.getByText("3 selected")).toBeInTheDocument();
  });

  it("resolves a folder session outside the global window for shift-select AND bulk archive", async () => {
    // Regression: the folder paginates independently of the global list, so it
    // can render a member (p3) the global window hasn't loaded. Projects-scope
    // selection must resolve rows against the folder's own query, not the global
    // list — otherwise p3 would toggle a count but silently drop from the range
    // and from the bulk action.
    projectsMock.push("Alpha");
    // Global window: only p1, p2 (p3 is beyond it).
    mockConversations([
      conv("p1", { labels: { omni_project: "Alpha" } }),
      conv("p2", { labels: { omni_project: "Alpha" } }),
    ]);
    // The folder's OWN query returns p1, p2, p3 — p3 is out-of-window.
    projectSessionsMock.current["Alpha"] = [
      conv("p1", { labels: { omni_project: "Alpha" } }),
      conv("p2", { labels: { omni_project: "Alpha" } }),
      conv("p3", { labels: { omni_project: "Alpha" } }),
    ];
    localStorage.setItem("omnigent:expanded-project-sections", JSON.stringify(["Alpha"]));
    renderSidebar();

    fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByTestId("projects-select-sessions"));

    // Shift-select p1 → p3: the range must span all three (including the
    // out-of-window p3), not collapse to a single toggle.
    fireEvent.click(await screen.findByRole("link", { name: "p1" }));
    fireEvent.click(screen.getByRole("link", { name: "p3" }), { shiftKey: true });
    await waitFor(() => {
      expect(screen.getByText("3 selected")).toBeInTheDocument();
    });

    // Bulk-archive must fire with ALL three ids — p3 must not be silently
    // dropped because the global window didn't resolve it.
    fireEvent.click(screen.getByTestId("bulk-archive"));
    await waitFor(() => {
      expect(bulkArchiveMock.mutate).toHaveBeenCalledTimes(1);
    });
    const [{ ids, archived }] = bulkArchiveMock.mutate.mock.calls[0];
    expect(archived).toBe(true);
    expect([...ids].sort()).toEqual(["p1", "p2", "p3"]);
  });

  it.each([
    ["the bar's Pin", () => fireEvent.click(screen.getByTestId("bulk-pin"))],
    [
      "⌘K's Pin selected",
      () => {
        const pin = Object.values(usePaletteCommandsStore.getState().groups)
          .flatMap((group) => group.commands)
          .find((candidate) => candidate.label === "Pin selected");
        act(() => pin?.run());
      },
    ],
  ])("pins projects-scope sessions in the folders' order from %s", async (_, pin) => {
    projectsMock.push("Alpha", "Beta");
    // Beta's session is in the global window; Alpha's comes only from its folder's query.
    mockConversations([conv("b0", { labels: { omni_project: "Beta" } })]);
    projectSessionsMock.current["Alpha"] = [conv("a0", { labels: { omni_project: "Alpha" } })];
    localStorage.setItem(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, JSON.stringify(["Alpha", "Beta"]));
    renderSidebar({ features: { quick_pick_palette: true } });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByTestId("projects-select-sessions"));
    fireEvent.click(await screen.findByRole("link", { name: "b0" }));
    fireEvent.click(screen.getByRole("link", { name: "a0" }));
    await waitFor(() => expect(screen.getByText("2 selected")).toBeInTheDocument());
    pin();

    expect(pinSessionsMock.mock.calls).toEqual([[["a0", "b0"]]]);
  });

  it.each([
    { collapse: true, selected: ["a0", "a1", "a2", "a3", "a4", "b0"] },
    { collapse: false, selected: ["a0", "a1", "a2", "a3", "a4", "a5", "a6", "b0"] },
  ])(
    "keeps a projects-scope shift range to the listed rows (collapse behind Show more: $collapse)",
    async ({ collapse, selected }) => {
      writeProjectFolderCollapse(collapse);
      projectsMock.push("Alpha", "Beta");
      mockConversations([
        ...Array.from({ length: 7 }, (_, i) =>
          conv(`a${i}`, { labels: { omni_project: "Alpha" }, updated_at: 100 - i }),
        ),
        conv("b0", { labels: { omni_project: "Beta" }, updated_at: 1 }),
      ]);
      localStorage.setItem(
        EXPANDED_PROJECT_SECTIONS_STORAGE_KEY,
        JSON.stringify(["Alpha", "Beta"]),
      );
      renderSidebar();

      fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(await screen.findByTestId("projects-select-sessions"));
      fireEvent.click(await screen.findByRole("link", { name: "a0" }));
      fireEvent.click(screen.getByRole("link", { name: "b0" }), { shiftKey: true });

      // When collapsed, a5 and a6 sit behind Alpha's Show more and fall outside the range.
      await waitFor(() => {
        expect(screen.getByText(`${selected.length} selected`)).toBeInTheDocument();
      });
      fireEvent.click(screen.getByTestId("bulk-archive"));
      await waitFor(() => {
        expect(bulkArchiveMock.mutate).toHaveBeenCalledTimes(1);
      });
      expect([...bulkArchiveMock.mutate.mock.calls[0][0].ids].sort()).toEqual(selected);
    },
  );

  it("includes a collapsed folder's held open session and its family in a projects-scope range", async () => {
    projectsMock.push("Alpha", "Beta", "Gamma");
    const family = { id: "fb", representative_id: "b1", pinned: false };
    mockConversations([
      conv("a0", { labels: { omni_project: "Alpha" }, updated_at: 5 }),
      conv("b0", { labels: { omni_project: "Beta" }, updated_at: 4 }),
      conv("b1", { labels: { omni_project: "Beta" }, updated_at: 3, family }),
      conv("b2", { labels: { omni_project: "Beta" }, updated_at: 2, family }),
      conv("g0", { labels: { omni_project: "Gamma" }, updated_at: 1 }),
    ]);
    localStorage.setItem(
      EXPANDED_PROJECT_SECTIONS_STORAGE_KEY,
      JSON.stringify(["Alpha", "Beta", "Gamma"]),
    );
    renderSidebar();
    fireEvent.click(await screen.findByRole("link", { name: "b1" }));
    fireEvent.click(screen.getByRole("button", { name: "Beta" }));
    expect(screen.queryByRole("link", { name: "b0" })).toBeNull();
    expect(screen.getByRole("link", { name: "b2" })).toBeVisible();
    expect(vi.mocked(useSessionNumberHotkeys).mock.lastCall?.[0]).toEqual(["a0", "b1", "b2", "g0"]);

    fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByTestId("projects-select-sessions"));
    fireEvent.click(await screen.findByRole("link", { name: "a0" }));
    fireEvent.click(screen.getByRole("link", { name: "g0" }), { shiftKey: true });
    await waitFor(() => {
      expect(screen.getByText("4 selected")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId("bulk-archive"));
    await waitFor(() => {
      expect(bulkArchiveMock.mutate).toHaveBeenCalledTimes(1);
    });
    expect([...bulkArchiveMock.mutate.mock.calls[0][0].ids].sort()).toEqual([
      "a0",
      "b1",
      "b2",
      "g0",
    ]);
  });

  it("keeps a selected folder session in bulk actions once it moves behind Show more", async () => {
    projectsMock.push("Alpha");
    const filed = (id: string, updatedAt: number) =>
      conv(id, { labels: { omni_project: "Alpha" }, updated_at: updatedAt });
    const rows = Array.from({ length: 6 }, (_, i) => filed(`a${i}`, 100 - i));
    // The global window holds only a0; a4 comes from the folder's own query.
    mockConversations([rows[0]!, conv("c1")]);
    projectSessionsMock.current["Alpha"] = rows;
    localStorage.setItem(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, JSON.stringify(["Alpha"]));
    renderSidebar();

    fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByTestId("projects-select-sessions"));
    fireEvent.click(await screen.findByRole("link", { name: "a4" }));
    // A newer session lands on top; the next render pushes a4 behind Show more.
    projectSessionsMock.current["Alpha"] = [filed("a_new", 200), ...rows];
    fireEvent.click(screen.getByRole("link", { name: "a0" }));
    await waitFor(() => {
      expect(screen.getByText("2 selected")).toBeInTheDocument();
    });
    expect(screen.queryByRole("link", { name: "a4" })).toBeNull();

    fireEvent.click(screen.getByTestId("bulk-archive"));
    await waitFor(() => {
      expect(bulkArchiveMock.mutate).toHaveBeenCalledTimes(1);
    });
    expect([...bulkArchiveMock.mutate.mock.calls[0][0].ids].sort()).toEqual(["a0", "a4"]);
  });

  it("keeps a folder's listed rows when older sessions are bulk-moved into it", async () => {
    projectsMock.push("Alpha");
    const alpha = Array.from({ length: 6 }, (_, i) =>
      conv(`a${i}`, { labels: { omni_project: "Alpha" }, updated_at: 100 - i }),
    );
    const older = [conv("old1", { updated_at: 2 }), conv("old2", { updated_at: 1 })];
    mockConversations([...alpha, ...older]);
    localStorage.setItem(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, JSON.stringify(["Alpha"]));
    renderSidebar();
    const alphaRowIds = () =>
      Array.from(
        document
          .querySelector('[data-project-order-name="Alpha"]')!
          .closest("section")!
          .querySelectorAll("[data-sidebar-session-id]"),
        (row) => row.getAttribute("data-sidebar-session-id"),
      );
    expect(alphaRowIds()).toEqual(["a0", "a1", "a2", "a3", "a4"]);

    fireEvent.click(screen.getByTestId("toggle-selection-mode"));
    fireEvent.click(screen.getByRole("link", { name: "old1" }));
    fireEvent.click(screen.getByRole("link", { name: "old2" }));
    // The move succeeds; filing keeps updated_at, so both sort below Alpha's six.
    bulkMoveMock.mutate.mockImplementation(
      (_variables: unknown, options?: { onSuccess?: () => void }) => options?.onSuccess?.(),
    );
    mockConversations([
      ...alpha,
      ...older.map((c) => ({ ...c, labels: { omni_project: "Alpha" } })),
    ]);
    fireEvent.pointerDown(screen.getByTestId("bulk-move-to-project"), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Alpha" }));

    expect(bulkMoveMock.mutate.mock.calls[0]?.[0]).toEqual({
      ids: ["old1", "old2"],
      project: "Alpha",
    });
    // Leaving selection renders the moved rows: they wait behind Show more.
    await waitFor(() => {
      expect(screen.queryByText("2 selected")).toBeNull();
    });
    expect(alphaRowIds()).toEqual(["a0", "a1", "a2", "a3", "a4"]);
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(alphaRowIds()).toEqual(["a0", "a1", "a2", "a3", "a4", "a5", "old1", "old2"]);
  });

  it("labels Delete with the owned count when the selection is mixed-ownership", async () => {
    // The flat "All sessions" list mixes the viewer's own sessions with ones
    // shared to them by other owners. Delete acts only on owned rows, so its
    // label must reflect the owned count — not the raw "N selected" — when they
    // differ. (Project folders are owner-only, so mixed ownership only arises in
    // the flat list, not a folder.)
    const mine = conv("mine", { owner: "viewer" });
    const theirs = conv("theirs", { owner: "someone_else" });
    mockConversations([mine, theirs]);
    renderSidebar();

    // Mixed ownership only shows on "All sessions"; the default "My sessions"
    // filter hides the shared row, so switch to All before selecting.
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.click(screen.getByTestId("session-filter-all"));

    fireEvent.click(screen.getByRole("button", { name: /select/i }));

    // Select both rows — "2 selected", but only the owned one is deletable.
    fireEvent.click(await screen.findByRole("link", { name: "mine" }));
    fireEvent.click(screen.getByRole("link", { name: /^theirs/ }));
    await waitFor(() => {
      expect(screen.getByText("2 selected")).toBeInTheDocument();
    });

    // Delete label carries the owned count (1), diverging from the "2 selected".
    expect(screen.getByRole("button", { name: "Delete 1" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
  });

  it("normal click after shift-select sets a new anchor", async () => {
    const sessions = [conv("s1"), conv("s2"), conv("s3"), conv("s4")];
    mockConversations(sessions);
    renderSidebar();

    const selectBtn = screen.getByRole("button", { name: /select/i });
    fireEvent.click(selectBtn);

    // Click s1 (anchor), shift-click s2 (range: s1, s2)
    fireEvent.click(screen.getByRole("link", { name: "s1" }));
    fireEvent.click(screen.getByRole("link", { name: "s2" }), { shiftKey: true });

    await waitFor(() => {
      expect(screen.getByText("2 selected")).toBeInTheDocument();
    });

    // Normal click on s4 (sets new anchor, toggles s4 on)
    fireEvent.click(screen.getByRole("link", { name: "s4" }));

    await waitFor(() => {
      expect(screen.getByText("3 selected")).toBeInTheDocument();
    });
  });

  it("anchor resets when exiting and re-entering selection mode", async () => {
    const sessions = [conv("s1"), conv("s2"), conv("s3")];
    mockConversations(sessions);
    renderSidebar();

    // Enter, click s1, exit
    fireEvent.click(screen.getByRole("button", { name: /select/i }));
    fireEvent.click(screen.getByRole("link", { name: "s1" }));
    fireEvent.click(screen.getByRole("button", { name: /exit/i }));

    // Re-enter, shift-click s3 — should single-toggle (no anchor)
    fireEvent.click(screen.getByRole("button", { name: /select/i }));
    fireEvent.click(screen.getByRole("link", { name: "s3" }), { shiftKey: true });

    await waitFor(() => {
      expect(screen.getByText("1 selected")).toBeInTheDocument();
    });
  });
});
