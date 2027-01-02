import { renderSidebar } from "@/test/sidebarTestHelpers";
import { conversation as conv, conversationPage } from "@/test/sidebarMockHelpers";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));

// Dropping an unpinned row onto a pinned row pins it into that slot. With no
// gap between the pins every value is renumbered: the new pin goes through the
// pin toggle and, once it's accepted, the existing pins through the batch
// reorder. The toggle is a real mutation so per-call callback behaviour holds.
// Unpinning from a row offers an Undo that re-pins into the same slot.
const mocks = vi.hoisted(() => ({
  pinned: [] as ReturnType<typeof conv>[],
  filterHonored: true,
  pinFn: vi.fn(),
  reorderPins: vi.fn(),
  moveNest: vi.fn(),
  moveProject: vi.fn(),
  projects: [] as { id: string; name: string }[],
  projectRows: [] as ReturnType<typeof conv>[],
}));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock, conversationPage: projectPage } =
    await import("@/test/sidebarMockHelpers");
  const { useMutation } = await import("@tanstack/react-query");
  const { PIN_WRITE_MUTATION_KEY } = await import("@/lib/sessionListCache");
  return {
    ...conversationHooksMock(),
    useProjects: () => ({ data: mocks.projects }),
    useProjectSessions: () => projectPage(mocks.projectRows),
    useMoveToProject: () => ({ mutate: mocks.moveProject }),
    usePinnedConversations: () => ({
      data: { conversations: mocks.pinned, filterHonored: mocks.filterHonored },
      isSuccess: true,
    }),
    useTogglePinnedConversation: () =>
      useMutation({
        mutationKey: PIN_WRITE_MUTATION_KEY,
        mutationFn: (vars: unknown) => mocks.pinFn(vars),
      }),
    useReorderPinnedConversations: () => ({ mutate: mocks.reorderPins }),
    useMoveToNest: () => ({ mutate: mocks.moveNest, isPending: false }),
  };
});
vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

import { useConversations } from "@/hooks/useConversations";
import { Toaster } from "@/components/ui/sonner";
import { toast } from "sonner";
import { PINNED_CONVERSATION_IDS_STORAGE_KEY } from "./sidebarNav";
import { writeSidebarOwnerFilter } from "@/lib/sessionFilterPreferences";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { usePaletteCommandsStore } from "@/store/paletteCommands";

const ROW_HEIGHT = 30;

// jsdom has no layout, so give each session row a stacked rect for dnd-kit's
// pointer collision; everything else stays zero-sized and never collides.
function stubRowRects() {
  return vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (
    this: Element,
  ) {
    const rows = [...document.querySelectorAll("li[data-sidebar-session-id]")];
    const index = rows.indexOf(this);
    if (index < 0) return new DOMRect(0, 0, 0, 0);
    return new DOMRect(0, index * ROW_HEIGHT, 200, ROW_HEIGHT);
  });
}

// The Pinned zone reaches 12px below its last pin, over the dragged row (never a target).
function stubPinZoneRect(pinnedRows: number) {
  const rowRect = vi.mocked(Element.prototype.getBoundingClientRect).getMockImplementation()!;
  vi.mocked(Element.prototype.getBoundingClientRect).mockImplementation(function (this: Element) {
    if (this.matches('[data-testid="sidebar-pin-drop-zone"]')) {
      return new DOMRect(0, 0, 200, pinnedRows * ROW_HEIGHT + 12);
    }
    return rowRect.call(this);
  });
}

function rowCenter(id: string) {
  const rows = [...document.querySelectorAll("li[data-sidebar-session-id]")];
  const index = rows.findIndex((row) => row.getAttribute("data-sidebar-session-id") === id);
  return { clientX: 50, clientY: index * ROW_HEIGHT + ROW_HEIGHT / 2 };
}

async function dropOnto(
  sourceId: string,
  targetId: string,
  { expectTarget = true, whileOver = () => {}, offsetY = 0 } = {},
) {
  const sources = document.querySelectorAll(`li[data-sidebar-session-id="${sourceId}"]`);
  expect(sources).toHaveLength(1);
  const source = sources[0];
  const start = rowCenter(sourceId);
  const center = rowCenter(targetId);
  const target = { ...center, clientY: center.clientY + offsetY };
  fireEvent.mouseDown(source, { button: 0, ...start });
  fireEvent.mouseMove(document, { clientX: start.clientX, clientY: start.clientY - 10 });
  await act(async () => {
    fireEvent.mouseMove(document, target);
  });
  expect(screen.queryByTestId("pin-order-insertion") !== null).toBe(expectTarget);
  whileOver();
  await act(async () => {
    fireEvent.mouseUp(document, target);
  });
}

beforeEach(() => {
  mocks.projects = [];
  mocks.projectRows = [];
  mocks.filterHonored = true;
  mocks.pinned = [
    conv("conv_a", { labels: { "omnigent.pinned": "1000" } }),
    conv("conv_b", { labels: { "omnigent.pinned": "1000" } }),
  ];
  vi.mocked(useConversations).mockImplementation(() =>
    conversationPage([conv("conv_c"), conv("conv_d")]),
  );
  stubRowRects();
});

afterEach(async () => {
  fireEvent.mouseUp(document);
  cleanup();
  localStorage.clear();
  await new Promise((resolve) => {
    setTimeout(resolve, 50);
  });
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

function stubNestDropZoneRects() {
  const rowRect = vi.mocked(Element.prototype.getBoundingClientRect).getMockImplementation()!;
  vi.mocked(Element.prototype.getBoundingClientRect).mockImplementation(function (this: Element) {
    if (this.matches('[data-testid="sidebar-chats-drop-zone"]')) {
      const rows = [...this.querySelectorAll("li[data-sidebar-session-id]")];
      if (!rows.length) return new DOMRect();
      const first = rowRect.call(rows[0]);
      const last = rowRect.call(rows[rows.length - 1]);
      return new DOMRect(0, first.top - 12, 200, last.bottom - first.top + 24);
    }
    if (this.matches('[data-testid="detach-nest-target"]')) return new DOMRect(0, 500, 100, 30);
    if (this.matches('[data-testid="sidebar-ungroup-drop-zone"]'))
      return new DOMRect(110, 500, 100, 30);
    return rowRect.call(this);
  });
}

it("joins at a nest's center and detaches into the session list", async () => {
  const family = { id: "conv_d", representative_id: "conv_d", pinned: false };
  const otherFamily = { id: "conv_other", representative_id: "conv_other", pinned: false };
  const destination = conv("conv_d", { family });
  vi.mocked(useConversations).mockReturnValue(
    conversationPage([
      conv("conv_c"),
      destination,
      conv("conv_other", { family: otherFamily }),
      conv("conv_member", { family: otherFamily }),
    ]),
  );
  stubNestDropZoneRects();
  renderSidebar({
    info: { ...FALLBACK_SERVER_INFO, sibling_sessions: true, session_nest_moves: true },
  });
  await dropOnto("conv_c", "conv_d", { expectTarget: false, offsetY: ROW_HEIGHT / 2 - 2 });
  expect(mocks.moveNest).not.toHaveBeenCalled();
  await dropOnto("conv_c", "conv_d", { expectTarget: false });
  expect(mocks.moveNest).toHaveBeenCalledWith({ id: "conv_c", destination });
  mocks.moveNest.mockClear();
  await dropOnto("conv_member", "conv_other", { expectTarget: false });
  expect(mocks.moveNest).not.toHaveBeenCalled();
  await dropOnto("conv_member", "conv_other", {
    expectTarget: false,
    offsetY: -ROW_HEIGHT / 2 - 2,
  });
  await dropOnto("conv_member", "conv_member", {
    expectTarget: false,
    offsetY: ROW_HEIGHT / 2 + 2,
  });
  await dropOnto("conv_member", "conv_c", { expectTarget: false });
  expect(mocks.moveNest).toHaveBeenCalledTimes(3);
  for (const [move] of mocks.moveNest.mock.calls)
    expect(move).toEqual({ id: "conv_member", destination: null });
  await dropOnto("conv_member", "conv_d", { expectTarget: false });
  expect(mocks.moveNest).toHaveBeenLastCalledWith({ id: "conv_member", destination });
  expect(mocks.moveProject).not.toHaveBeenCalled();
  expect(mocks.pinFn).not.toHaveBeenCalled();
  mocks.moveNest.mockClear();
  await dropOnto("conv_other", "conv_d", { expectTarget: false, offsetY: ROW_HEIGHT / 2 - 2 });
  expect(mocks.moveNest).not.toHaveBeenCalled();
  const member = document.querySelector('li[data-sidebar-session-id="conv_member"]')!;
  const rowsBefore = [...document.querySelectorAll("li[data-sidebar-session-id]")];
  const start = rowCenter("conv_member");
  fireEvent.mouseDown(member, { button: 0, ...start });
  fireEvent.mouseMove(document, { clientX: start.clientX, clientY: start.clientY - 10 });
  const target = await screen.findByTestId("detach-nest-target");
  expect(target.parentElement).toHaveClass("absolute", "top-full");
  expect(document.querySelector("nav")).not.toContainElement(target);
  expect([...document.querySelectorAll("li[data-sidebar-session-id]")]).toEqual(rowsBefore);
  const drop = { clientX: 50, clientY: 515 };
  await act(async () => {
    fireEvent.mouseMove(document, drop);
  });
  await act(async () => {
    fireEvent.mouseUp(document, drop);
  });
  expect(mocks.moveNest).toHaveBeenLastCalledWith({ id: "conv_member", destination: null });
}, 15_000);

it.each([
  { factoryRole: false, factoryAvailable: true },
  { factoryRole: true, factoryAvailable: true },
  { factoryRole: true, factoryAvailable: false },
])(
  "gates project-nest filing on Factory availability: %j",
  async ({ factoryRole, factoryAvailable }) => {
    const projectFixed = factoryRole && factoryAvailable;
    const family = { id: "conv_d", representative_id: "conv_d", pinned: false };
    stubNestDropZoneRects();
    mocks.projects = [{ id: "project", name: "Demo" }];
    mocks.projectRows = [
      conv("conv_d", {
        family,
        project_id: "project",
        ...(factoryRole ? { labels: { "omnigent.project_identity_id": "reviewer-role" } } : {}),
      }),
      conv("conv_member", { family, project_id: "project" }),
    ];
    vi.mocked(useConversations).mockReturnValue(conversationPage([]));
    renderSidebar({
      info: {
        ...FALLBACK_SERVER_INFO,
        factory_available: factoryAvailable,
        sibling_sessions: true,
        session_nest_moves: true,
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Demo" }));
    await waitFor(() =>
      expect(document.querySelector('li[data-sidebar-session-id="conv_d"]')).not.toBeNull(),
    );
    const head = document.querySelector('li[data-sidebar-session-id="conv_d"]')!;
    const headStart = rowCenter("conv_d");
    fireEvent.mouseDown(head, { button: 0, ...headStart });
    fireEvent.mouseMove(document, { clientX: headStart.clientX, clientY: headStart.clientY - 10 });
    if (projectFixed) {
      expect(screen.queryByTestId("detach-nest-target")).not.toBeInTheDocument();
      expect(screen.queryByTestId("sidebar-ungroup-drop-zone")).not.toBeInTheDocument();
    } else {
      expect(await screen.findByTestId("detach-nest-target")).toBeInTheDocument();
      expect(screen.getByTestId("sidebar-ungroup-drop-zone")).toBeInTheDocument();
    }
    await act(async () => {
      fireEvent.mouseMove(document, { clientX: 150, clientY: 515 });
    });
    await act(async () => {
      fireEvent.mouseUp(document, { clientX: 150, clientY: 515 });
    });
    if (projectFixed) expect(mocks.moveProject).not.toHaveBeenCalled();
    else expect(mocks.moveProject).toHaveBeenLastCalledWith({ id: "conv_d", project: "" });
  },
  15_000,
);

describe("dropping an unpinned session onto a pinned row", () => {
  it("doesn't pin a Factory role's current session", async () => {
    vi.mocked(useConversations).mockReturnValue(
      conversationPage([
        conv("conv_c", { labels: { "omnigent.project_identity_id": "reviewer-role" } }),
        conv("conv_d"),
      ]),
    );
    renderSidebar({ info: { ...FALLBACK_SERVER_INFO, factory_available: true } });
    await dropOnto("conv_c", "conv_b");
    expect(mocks.pinFn).not.toHaveBeenCalled();
    expect(mocks.reorderPins).not.toHaveBeenCalled();
  });

  it.each([false, true])(
    "pins it into that slot and renumbers the existing pins (Factory-off role=%s)",
    async (factoryRole) => {
      if (factoryRole)
        vi.mocked(useConversations).mockReturnValue(
          conversationPage([
            conv("conv_c", { labels: { "omnigent.project_identity_id": "reviewer-role" } }),
            conv("conv_d"),
          ]),
        );
      const family = { id: "family", representative_id: "conv_b", pinned: true, pinned_at: "1000" };
      mocks.pinned[1].family = family;
      mocks.pinned.push(conv("conv_peer", { family }));
      mocks.pinFn.mockResolvedValue({});
      renderSidebar({ info: { ...FALLBACK_SERVER_INFO, factory_available: !factoryRole } });

      await dropOnto("conv_c", "conv_b");

      expect(mocks.pinFn).toHaveBeenCalledExactlyOnceWith({
        id: "conv_c",
        pinned: true,
        pinnedAt: 1001,
      });
      await waitFor(() =>
        expect(mocks.reorderPins).toHaveBeenCalledExactlyOnceWith([
          { id: "conv_b", pinnedAt: 1002 },
        ]),
      );
      await dropOnto("conv_a", "conv_peer", { expectTarget: false });
      await dropOnto("conv_peer", "conv_a", { expectTarget: false });
      expect(mocks.pinFn).toHaveBeenCalledOnce();
      expect(mocks.reorderPins).toHaveBeenCalledOnce();
    },
  );

  it("pins it below the last pinned row when dropped on that row's lower half", async () => {
    mocks.pinned[1].labels = { "omnigent.pinned": "2000" };
    mocks.pinFn.mockResolvedValue({});
    renderSidebar();

    await dropOnto("conv_c", "conv_b", {
      offsetY: ROW_HEIGHT / 4,
      whileOver: () => {
        const line = screen.getByTestId("pin-order-insertion");
        expect(screen.getByRole("link", { name: "conv_b" }).closest("li")).toContainElement(line);
        expect(line).toHaveAttribute("style", "bottom: 0px;");
      },
    });

    await waitFor(() =>
      expect(mocks.pinFn).toHaveBeenCalledExactlyOnceWith({
        id: "conv_c",
        pinned: true,
        pinnedAt: 2001,
      }),
    );
    expect(mocks.reorderPins).not.toHaveBeenCalled();
  });

  it("pins it after the last pin when released in the gap below it, even ahead of the clock", async () => {
    const last = Date.now() + 60_000;
    mocks.pinned[1].labels = { "omnigent.pinned": String(last) };
    mocks.pinFn.mockResolvedValue({});
    stubPinZoneRect(2);
    renderSidebar();

    await dropOnto("conv_c", "conv_b", { expectTarget: false, offsetY: ROW_HEIGHT / 2 + 6 });

    await waitFor(() =>
      expect(mocks.pinFn).toHaveBeenCalledExactlyOnceWith({
        id: "conv_c",
        pinned: true,
        pinnedAt: last + 1,
      }),
    );
    expect(mocks.reorderPins).not.toHaveBeenCalled();
  });

  it("pins it below a pinned family shown without its representative", async () => {
    mocks.pinned[1].labels = { "omnigent.pinned": "2000" };
    const family = { id: "family", representative_id: "parent", pinned: true, pinned_at: "3000" };
    mocks.pinned.push(conv("conv_member", { family }));
    mocks.pinFn.mockResolvedValue({});
    stubPinZoneRect(3);
    renderSidebar();

    await dropOnto("conv_c", "conv_member", { expectTarget: false, offsetY: ROW_HEIGHT / 2 + 6 });

    await waitFor(() =>
      expect(mocks.pinFn).toHaveBeenCalledExactlyOnceWith({
        id: "conv_c",
        pinned: true,
        pinnedAt: 3001,
      }),
    );
    expect(mocks.reorderPins).not.toHaveBeenCalled();
  });

  it.each([false, true])(
    "does not reorder a nested member with a legacy pin (family pinned: %s)",
    async (pinned) => {
      const family = { id: "family", representative_id: "conv_b", pinned, pinned_at: "500" };
      mocks.pinned = mocks.pinned.map((row) => ({ ...row, family }));
      renderSidebar();
      await dropOnto("conv_a", "conv_b", { expectTarget: false });
      expect(mocks.reorderPins).not.toHaveBeenCalled();
      expect(mocks.pinFn).not.toHaveBeenCalled();
    },
  );

  it("does not drag a nested member whose representative is outside the loaded window", async () => {
    mocks.pinned[1].labels = { "omnigent.pinned": "2000" };
    // A not-yet-migrated pin shown without its pinned family's representative.
    const family = { id: "family", representative_id: "parent", pinned: true, pinned_at: "500" };
    localStorage.setItem(PINNED_CONVERSATION_IDS_STORAGE_KEY, JSON.stringify(["conv_c"]));
    vi.mocked(useConversations).mockImplementation(() =>
      conversationPage([conv("conv_c", { family }), conv("conv_d")]),
    );
    renderSidebar();

    const member = screen.getByText("conv_c").closest("li")!;
    fireEvent.mouseEnter(member);
    expect(member.querySelector('[data-testid="quick-pin-conversation"]')).toBeNull();
    await dropOnto("conv_c", "conv_b", {
      offsetY: ROW_HEIGHT / 4,
      expectTarget: false,
    });

    expect(mocks.reorderPins).not.toHaveBeenCalled();
    expect(mocks.pinFn).not.toHaveBeenCalled();
  });

  it("leaves the existing pins alone when the new pin is rejected (e.g. at the pin cap)", async () => {
    mocks.pinFn.mockRejectedValue(new Error("You can pin up to 30 sessions."));
    renderSidebar();

    await dropOnto("conv_c", "conv_b");

    await waitFor(() => expect(mocks.pinFn).toHaveBeenCalledOnce());
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(mocks.reorderPins).not.toHaveBeenCalled();
  });

  it("ignores a second drop while the first pin is saving, and still renumbers for the first", async () => {
    let resolveFirst!: () => void;
    mocks.pinFn.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveFirst = resolve;
        }),
    );
    renderSidebar();

    await dropOnto("conv_c", "conv_b");
    await waitFor(() => expect(mocks.pinFn).toHaveBeenCalledOnce());
    // Pinned rows take no drops while a pin write is saving.
    await dropOnto("conv_d", "conv_a", { expectTarget: false });
    expect(mocks.pinFn).toHaveBeenCalledOnce();

    await act(async () => {
      resolveFirst();
    });
    await waitFor(() =>
      expect(mocks.reorderPins).toHaveBeenCalledExactlyOnceWith([{ id: "conv_b", pinnedAt: 1002 }]),
    );
  });

  it("offers no pinned-row reordering when the server can't store pins", async () => {
    mocks.filterHonored = false;
    mocks.pinFn.mockResolvedValue({});
    localStorage.setItem(PINNED_CONVERSATION_IDS_STORAGE_KEY, JSON.stringify(["conv_d"]));
    stubPinZoneRect(3);
    renderSidebar();

    await dropOnto("conv_b", "conv_a", { expectTarget: false });
    expect(mocks.pinFn).not.toHaveBeenCalled();
    // Released below the label-less local pin, it pins through the plain toggle.
    await dropOnto("conv_c", "conv_d", { expectTarget: false, offsetY: ROW_HEIGHT / 2 + 6 });

    await waitFor(() =>
      expect(mocks.pinFn).toHaveBeenCalledExactlyOnceWith({ id: "conv_c", pinned: true }),
    );
    expect(mocks.reorderPins).not.toHaveBeenCalled();
  });

  it("disables the other rows' pin buttons while a pin is saving", async () => {
    let resolvePin!: () => void;
    mocks.pinFn.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolvePin = resolve;
        }),
    );
    renderSidebar();
    const pinButton = (id: string) =>
      screen
        .getByRole("link", { name: id })
        .closest("li")!
        .querySelector<HTMLElement>('[data-testid="quick-pin-conversation"]')!;

    fireEvent.click(pinButton("conv_c"));
    await waitFor(() => expect(mocks.pinFn).toHaveBeenCalledOnce());
    await waitFor(() => expect(pinButton("conv_d")).toHaveAttribute("aria-disabled", "true"));
    fireEvent.click(pinButton("conv_d"));
    expect(mocks.pinFn).toHaveBeenCalledOnce();

    await act(async () => {
      resolvePin();
    });
    await waitFor(() => expect(pinButton("conv_d")).toHaveAttribute("aria-disabled", "false"));
  });
});

describe("moving a pinned session from ⌘K", () => {
  const QUICK_PICK = { quick_pick_palette: true };
  beforeEach(() => {
    mocks.pinned = [
      conv("conv_a", { labels: { "omnigent.pinned": "1000" } }),
      conv("conv_b", { labels: { "omnigent.pinned": "2000" } }),
      conv("conv_e", { labels: { "omnigent.pinned": "3000" } }),
    ];
  });
  afterEach(() => usePaletteCommandsStore.setState({ groups: {} }));

  const pinOrderCommands = () =>
    usePaletteCommandsStore.getState().groups["sidebar-pin-order"]?.commands ?? [];
  const pinOrderLabels = () =>
    pinOrderCommands()
      .filter((command) => command.availability?.available !== false)
      .map((command) => command.label);
  const run = (label: string) =>
    act(() =>
      pinOrderCommands()
        .find((command) => command.label === label)!
        .run(),
    );

  it("moves the open pin up through the same order write as a drop", async () => {
    renderSidebar({ route: "/c/conv_b", routePattern: "/c/:conversationId", features: QUICK_PICK });
    await waitFor(() =>
      expect(pinOrderLabels()).toEqual(["Move up in Pinned", "Move down in Pinned"]),
    );
    run("Move up in Pinned");
    expect(mocks.reorderPins).toHaveBeenCalledExactlyOnceWith([{ id: "conv_b", pinnedAt: 999 }]);
  });

  it("moves the last pin to the top", async () => {
    renderSidebar({ route: "/c/conv_e", routePattern: "/c/:conversationId", features: QUICK_PICK });
    await waitFor(() =>
      expect(pinOrderLabels()).toEqual(["Move to top of Pinned", "Move up in Pinned"]),
    );
    run("Move to top of Pinned");
    expect(mocks.reorderPins).toHaveBeenCalledExactlyOnceWith([{ id: "conv_e", pinnedAt: 999 }]);
  });

  it("offers no moves for an unpinned session, without server-stored pins, or with the flag off", async () => {
    const { unmount } = renderSidebar({
      route: "/c/conv_c",
      routePattern: "/c/:conversationId",
      features: QUICK_PICK,
    });
    await screen.findByRole("link", { name: "conv_c" });
    expect(pinOrderLabels()).toEqual([]);
    unmount();

    mocks.filterHonored = false;
    const second = renderSidebar({
      route: "/c/conv_b",
      routePattern: "/c/:conversationId",
      features: QUICK_PICK,
    });
    await screen.findByRole("link", { name: "conv_b" });
    expect(pinOrderLabels()).toEqual([]);
    second.unmount();

    mocks.filterHonored = true;
    renderSidebar({ route: "/c/conv_b", routePattern: "/c/:conversationId", features: {} });
    await screen.findByRole("link", { name: "conv_b" });
    expect(pinOrderLabels()).toEqual([]);
  });
});

describe("unpinning from a sidebar row", () => {
  const row = (id: string) => screen.getByRole("link", { name: id }).closest("li")!;

  it("hides pin and unpin controls on a nested member with an existing personal pin", () => {
    const family = { id: "conv_b", representative_id: "conv_b", pinned: true, pinned_at: "2000" };
    mocks.pinned = mocks.pinned.map((session) => ({ ...session, family }));
    renderSidebar();
    expect(row("conv_a").querySelector('[data-testid="quick-pin-conversation"]')).toBeNull();
    fireEvent.contextMenu(screen.getByRole("link", { name: "conv_a" }));
    expect(screen.queryByTestId("pin-conversation")).toBeNull();
    expect(mocks.pinFn).not.toHaveBeenCalled();
  });

  beforeEach(() => {
    vi.spyOn(globalThis, "setTimeout");
  });

  // Sonner keeps toasts in module state across mounts. The pill's close timer outlasts the
  // test, and must not fire once the page is gone.
  afterEach(() => {
    toast.dismiss();
    for (const { value } of vi.mocked(setTimeout).mock.results) clearTimeout(value);
  });

  it.each([
    [
      "quick-pin button",
      () => fireEvent.click(row("conv_a").querySelector('[data-testid="quick-pin-conversation"]')!),
    ],
    [
      "kebab Unpin item",
      () => {
        // Radix DropdownMenu opens on pointerdown, not click.
        fireEvent.pointerDown(
          row("conv_a").querySelector('[data-testid="conversation-actions"]')!,
          {
            button: 0,
          },
        );
        fireEvent.click(screen.getByTestId("pin-conversation"));
      },
    ],
  ])("offers an Undo from the %s that re-pins into the old slot", async (_name, unpin) => {
    mocks.pinFn.mockResolvedValue({});
    render(<Toaster />);
    renderSidebar();

    unpin();

    await waitFor(() =>
      expect(mocks.pinFn).toHaveBeenCalledExactlyOnceWith({ id: "conv_a", pinned: false }),
    );
    const pill = await screen.findByTestId("unpin-undo-toast-item");
    expect(pill).toHaveTextContent("Unpinned session");
    expect(pill).toHaveTextContent("conv_a");
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() =>
      expect(mocks.pinFn).toHaveBeenLastCalledWith({ id: "conv_a", pinned: true, pinnedAt: 1000 }),
    );
    await waitFor(() => expect(pill).not.toBeInTheDocument());
  });
});

describe("Custom session order", () => {
  const rowOrder = () =>
    [...document.querySelectorAll("li[data-sidebar-session-id]")].map((row) =>
      row.getAttribute("data-sidebar-session-id"),
    );
  const saved = () => JSON.parse(localStorage.getItem("omnigent:sidebar-view") ?? "{}");
  const link = (id: string) => screen.getByRole("link", { name: id });
  const renderGrouping = () => renderSidebar({ features: { sidebar_grouping_ui: true } });
  const listRows = (...extra: ReturnType<typeof conv>[]) =>
    vi
      .mocked(useConversations)
      .mockImplementation(() =>
        conversationPage([
          conv("conv_c", { created_at: 3, updated_at: 10 }),
          conv("conv_d", { created_at: 2, updated_at: 30, status: "running" }),
          conv("conv_e", { created_at: 1, updated_at: 20 }),
          ...extra,
        ]),
      );

  beforeEach(() => {
    mocks.pinned = [];
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ ordering: "created" }));
    listRows();
  });
  afterEach(() => {
    localStorage.clear();
  });
  // The pinned-style line marks the slot: above the target when dragging up, below when down.
  const expectLine = (id: string, edge: "top" | "bottom") => {
    const line = screen.getByTestId("session-order-insertion");
    expect(link(id).closest("li")).toContainElement(line);
    expect(line).toHaveAttribute("style", `${edge}: 0px;`);
  };

  it.each([
    ["conv_c", "conv_e", -10, "top", ["conv_d", "conv_c", "conv_e"]],
    ["conv_e", "conv_c", 10, "bottom", ["conv_c", "conv_e", "conv_d"]],
  ] as const)("inserts %s on the pointed edge of %s", async (from, to, offsetY, edge, expected) => {
    renderGrouping();
    await dropOnto(from, to, {
      expectTarget: false,
      offsetY,
      whileOver: () => expectLine(to, edge),
    });
    expect(rowOrder()).toEqual(expected);
  });

  const nestedFamily = { id: "family", representative_id: "head", pinned: false };
  const nestedRows = ["head", "one", "two", "three", "end"].map((id, index) =>
    conv(id, {
      created_at: 10 - index,
      updated_at: 10 - index,
      family: id === "end" ? null : nestedFamily,
    }),
  );
  const renderNested = (rows = nestedRows) => {
    vi.mocked(useConversations).mockReturnValue(conversationPage(rows));
    stubNestDropZoneRects();
    return renderSidebar({
      info: {
        ...FALLBACK_SERVER_INFO,
        features: { sidebar_grouping_ui: true },
        sibling_sessions: true,
        session_nest_moves: true,
      },
    });
  };

  it("inserts between siblings without detaching, including after remount", async () => {
    renderNested();
    await dropOnto("three", "one", {
      expectTarget: false,
      offsetY: 4,
      whileOver: () => expectLine("one", "bottom"),
    });
    expect(mocks.moveNest).not.toHaveBeenCalled();
    expect(rowOrder()).toEqual(["head", "one", "three", "two", "end"]);
    cleanup();
    renderNested();
    expect(rowOrder()).toEqual(["head", "one", "three", "two", "end"]);
  });

  it("keeps the sibling slot when the pointer lands in the one-pixel row gap", async () => {
    renderNested();
    const rowRect = vi.mocked(Element.prototype.getBoundingClientRect).getMockImplementation()!;
    vi.mocked(Element.prototype.getBoundingClientRect).mockImplementation(function (this: Element) {
      const rect = rowRect.call(this);
      if (!this.matches("li[data-sidebar-session-id]")) return rect;
      return new DOMRect(rect.left, rect.top + 0.5, rect.width, rect.height - 1);
    });
    await dropOnto("three", "two", {
      expectTarget: false,
      offsetY: -ROW_HEIGHT / 2,
      whileOver: () => expectLine("two", "top"),
    });
    expect(mocks.moveNest).not.toHaveBeenCalled();
    expect(rowOrder()).toEqual(["head", "one", "three", "two", "end"]);
  });

  it("does not detach on a self-drop or when a head is dragged over its own child", async () => {
    renderNested();
    await dropOnto("two", "two", { expectTarget: false, offsetY: 11 });
    await dropOnto("head", "two", { expectTarget: false, offsetY: -11 });
    expect(mocks.moveNest).not.toHaveBeenCalled();
    expect(saved().ordering).toBe("created");
  });

  it("places an optimistically detached child immediately and rolls back a rejected move", async () => {
    const { setOpen } = renderNested();
    await dropOnto("two", "head", { expectTarget: false, offsetY: -10 });
    const [, options] = mocks.moveNest.mock.calls[0];
    vi.mocked(useConversations).mockReturnValue(
      conversationPage(
        nestedRows.map((row) => (row.id === "two" ? { ...row, family: null } : row)),
      ),
    );
    setOpen(true);
    expect(rowOrder()).toEqual(["two", "head", "one", "three", "end"]);
    expect(saved().ordering).toBe("created");
    vi.mocked(useConversations).mockReturnValue(conversationPage(nestedRows));
    act(() => options.onSettled());
    setOpen(true);
    expect(rowOrder()).toEqual(["head", "one", "two", "three", "end"]);
    expect(saved().ordering).toBe("created");
  });

  it("keeps automatic ordering on adjacent drops that change nothing", async () => {
    renderNested();
    await dropOnto("two", "one", { expectTarget: false, offsetY: 10 });
    expect(saved().ordering).toBe("created");
    await dropOnto("end", "head", { expectTarget: false, offsetY: 10 });
    expect(saved().ordering).toBe("created");
    expect(mocks.moveNest).not.toHaveBeenCalled();
  });

  it("does not detach at the edge of a stand-in head while the representative is missing", async () => {
    renderNested(nestedRows.filter((row) => row.id !== "head"));
    await dropOnto("two", "three", { expectTarget: false, offsetY: -10 });
    expect(mocks.moveNest).not.toHaveBeenCalled();
    expect(saved().ordering).toBe("created");
  });

  it("draws the line past children even when nest changes are disabled", async () => {
    vi.mocked(useConversations).mockReturnValue(conversationPage(nestedRows));
    renderGrouping();
    await dropOnto("end", "head", {
      expectTarget: false,
      offsetY: 10,
      whileOver: () => {
        expect(screen.getByTestId("session-order-insertion")).toHaveStyle({ bottom: "-90px" });
      },
    });
    expect(mocks.moveNest).not.toHaveBeenCalled();
  });

  it("promotes before a root only when detachment succeeds", async () => {
    renderNested();
    await dropOnto("two", "end", {
      expectTarget: false,
      offsetY: -10,
      whileOver: () => expectLine("end", "top"),
    });
    expect(mocks.moveNest).toHaveBeenCalledTimes(1);
    const [move, options] = mocks.moveNest.mock.calls[0];
    expect(move).toEqual({ id: "two", destination: null });
    expect(saved().ordering).toBe("created");
    act(() => options.onSuccess());
    cleanup();
    renderNested(nestedRows.map((row) => (row.id === "two" ? { ...row, family: null } : row)));
    expect(rowOrder()).toEqual(["head", "one", "three", "two", "end"]);
  });

  it("joins a family in the indicated middle slot", async () => {
    renderNested();
    await dropOnto("end", "two", {
      expectTarget: false,
      offsetY: 10,
      whileOver: () => expectLine("two", "bottom"),
    });
    expect(mocks.moveNest).toHaveBeenCalledTimes(1);
    const [move, options] = mocks.moveNest.mock.calls[0];
    expect(move).toEqual({ id: "end", destination: nestedRows[2] });
    expect(saved().ordering).toBe("created");
    act(() => options.onSuccess());
    cleanup();
    renderNested(nestedRows.map((row) => ({ ...row, family: nestedFamily })));
    expect(rowOrder()).toEqual(["head", "one", "two", "end", "three"]);
  });

  it.each([false, true])(
    "moves whole families by drag and menu (collapsed: %s)",
    async (collapsed) => {
      const family = { id: "conv_c", representative_id: "conv_c", pinned: false };
      vi.mocked(useConversations).mockImplementation(() =>
        conversationPage([
          conv("conv_c", { created_at: 1, updated_at: 10, family }),
          conv("conv_peer", { created_at: 2, updated_at: 20, family }),
          conv("conv_d", { created_at: 3, updated_at: 30 }),
        ]),
      );
      localStorage.setItem(
        "omnigent:sidebar-view",
        JSON.stringify({
          ordering: "custom",
          custom: { base: "created", since: 100, ids: ["conv_c", "conv_peer", "conv_d"] },
        }),
      );
      renderGrouping();
      if (collapsed)
        fireEvent.click(screen.getByRole("button", { name: "Collapse session family" }));
      const familyRows = collapsed ? ["conv_c"] : ["conv_c", "conv_peer"];

      await dropOnto("conv_c", "conv_d", { expectTarget: false });
      expect(rowOrder()).toEqual(["conv_d", ...familyRows]);
      // dnd-kit retains its document click guard for 50 ms after a drag.
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 50);
        });
      });
      fireEvent.pointerDown(
        link("conv_c").closest("li")!.querySelector('[data-testid="conversation-actions"]')!,
        { button: 0 },
      );
      expect(screen.getByTestId("move-session-up")).not.toHaveAttribute("aria-disabled", "true");
      fireEvent.click(screen.getByTestId("move-session-up"));
      expect(saved().custom.ids).toEqual(["conv_c", "conv_d"]);
      expect(rowOrder()).toEqual([...familyRows, "conv_d"]);
      fireEvent.contextMenu(link("conv_c"));
      fireEvent.click(screen.getByTestId("move-session-down"));
      expect(rowOrder()).toEqual(["conv_d", ...familyRows]);
      expect(saved().custom.ids).toEqual(["conv_d", "conv_c"]);

      cleanup();
      renderGrouping();
      expect(rowOrder()).toEqual(["conv_d", ...familyRows]);
      if (collapsed) fireEvent.click(screen.getByRole("button", { name: "Expand session family" }));
      expect(rowOrder()).toEqual(["conv_d", "conv_c", "conv_peer"]);
      fireEvent.contextMenu(link("conv_peer"));
      expect(screen.queryByTestId("move-session-up")).toBeNull();
      expect(screen.queryByTestId("move-session-down")).toBeNull();
    },
  );

  it("starts from the order on screen on drop, not hover, and never follows the row's link", async () => {
    renderGrouping();
    expect(rowOrder()).toEqual(["conv_c", "conv_d", "conv_e"]);

    await dropOnto("conv_e", "conv_c", {
      expectTarget: false,
      whileOver: () => {
        expect(rowOrder()).toEqual(["conv_c", "conv_d", "conv_e"]);
        expectLine("conv_c", "top");
      },
    });

    expect(rowOrder()).toEqual(["conv_e", "conv_c", "conv_d"]);
    expect(saved()).toMatchObject({
      ordering: "custom",
      custom: { base: "created", since: 30, ids: ["conv_e", "conv_c", "conv_d"] },
    });
    // dnd-kit hides the drag's trailing click from React; only the next press may navigate.
    const row = link("conv_e").closest("li")!;
    expect(fireEvent.click(row, { detail: 1 })).toBe(false);
    fireEvent.pointerDown(row);
    expect(fireEvent.click(row, { detail: 1 })).toBe(true);
  });

  it("only takes drops from the dragged session's own group, including onto shared rows", async () => {
    localStorage.setItem(
      "omnigent:sidebar-view",
      JSON.stringify({ grouping: "status", ordering: "created" }),
    );
    writeSidebarOwnerFilter("all");
    listRows(conv("conv_f", { created_at: 0, updated_at: 0, owner: "other@example.com" }));
    renderGrouping();
    expect(rowOrder()).toEqual(["conv_d", "conv_c", "conv_e", "conv_f"]);
    // A shared row holds a place in the order but can't be moved itself.
    fireEvent.contextMenu(link("conv_f"));
    expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
    expect(screen.queryByTestId("move-session-up")).toBeNull();
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });

    await dropOnto("conv_e", "conv_d", {
      expectTarget: false,
      whileOver: () => expect(screen.queryByTestId("session-order-insertion")).toBeNull(),
    });
    expect(rowOrder()).toEqual(["conv_d", "conv_c", "conv_e", "conv_f"]);
    expect(saved().ordering).toBe("created");

    await dropOnto("conv_e", "conv_c", { expectTarget: false });
    expect(rowOrder()).toEqual(["conv_d", "conv_e", "conv_c", "conv_f"]);
    await dropOnto("conv_c", "conv_f", {
      expectTarget: false,
      whileOver: () => expectLine("conv_f", "bottom"),
    });
    expect(rowOrder()).toEqual(["conv_d", "conv_e", "conv_f", "conv_c"]);
  });

  it.each([
    [
      "row menu",
      (id: string) =>
        fireEvent.pointerDown(
          link(id).closest("li")!.querySelector('[data-testid="conversation-actions"]')!,
          { button: 0 },
        ),
    ],
    ["right-click menu", (id: string) => fireEvent.contextMenu(link(id))],
  ])("moves a session down and up from its %s", (_menu, openMenu) => {
    // A just-created row has no server id yet, so it is never a Move target.
    listRows(conv("temp:new", { created_at: 99, updated_at: 99, provisional: true }));
    renderGrouping();

    openMenu("conv_c");
    expect(screen.getByTestId("move-session-up")).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(screen.getByTestId("move-session-down"));
    expect(rowOrder()).toEqual(["conv_d", "conv_c", "conv_e"]);

    openMenu("conv_e");
    expect(screen.getByTestId("move-session-down")).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(screen.getByTestId("move-session-up"));
    expect(rowOrder()).toEqual(["conv_d", "conv_e", "conv_c"]);
    expect(saved().custom.ids).toEqual(["conv_d", "conv_e", "conv_c"]);
  });
});
