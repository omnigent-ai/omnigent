import { renderSidebar } from "@/test/sidebarTestHelpers";
import { conversationPage } from "@/test/sidebarMockHelpers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));

// Tests for the sidebar kebab's "Restart session" item. Contract: the item
// renders wherever "Stop session" does (a restart stops first, so it applies
// to the same stoppable, runner-online sessions), is owner-gated (disabled +
// tooltip for non-owners), and confirms through a dialog before firing the
// stop+relaunch mutation. See ConversationRow in Sidebar.tsx.

import type * as RunnerHealthProviderModule from "@/hooks/RunnerHealthProvider";

import { cleanup, fireEvent, screen } from "@testing-library/react";

// Controllable restart mutation + runner-liveness lookup, declared via
// vi.hoisted so the vi.mock factories can reference them.
const mocks = vi.hoisted(() => ({
  restart: {
    mutate: vi.fn(),
    mutateAsync: vi.fn((_id: string) => Promise.resolve({})),
    isPending: false,
  },
  restartPending: vi.fn<(id: string | undefined) => boolean>(() => false),
  runnerOnline: vi.fn<(id: string | undefined) => boolean | undefined>(() => undefined),
}));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useRestartSession: () => mocks.restart,
    useRestartPending: (id: string | undefined) => mocks.restartPending(id),
  };
});

vi.mock("@/hooks/RunnerHealthProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof RunnerHealthProviderModule>()),
  useSessionRunnerOnline: (id: string | undefined) => mocks.runnerOnline(id),
}));

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));
// Force a multi-user (non-local) server so the "Shared with me" tab renders —
// jsdom's default loopback origin would otherwise read as single-user and hide
// the tabs the shared-session row actions rely on.
vi.mock("@/lib/serverOrigin", () => ({ isCurrentServerLocal: () => false }));

import { type Conversation, useConversations } from "@/hooks/useConversations";

const useConvMock = vi.mocked(useConversations);

// Owner (permission_level null) of a host-spawned session → stoppable.
const HOST_SPAWNED: Conversation = {
  id: "conv_1",
  object: "conversation",
  title: "My Session",
  created_at: 1_700_000_000,
  updated_at: 1_700_000_000,
  labels: {},
  permission_level: null,
  host_id: "host_a1b2",
  runner_id: "runner_token_abc",
  status: "idle",
};

function mockConversations(conversations: Conversation[]) {
  const withData = conversationPage(conversations);
  useConvMock.mockImplementation(() => withData);
}

/** Open the row's action dropdown (Radix opens on pointerdown, not click). */
function openKebab() {
  fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
}

beforeEach(() => {
  // The sidebar persists the selected session tab across renders; clear it so
  // every test starts from the default tab.
  window.localStorage.clear();
  window.sessionStorage.clear();
  mocks.restart.mutate.mockReset();
  mocks.restart.mutateAsync.mockReset().mockImplementation((_id: string) => Promise.resolve({}));
  mocks.restartPending.mockReset().mockReturnValue(false);
  mocks.runnerOnline.mockReset();
  mocks.runnerOnline.mockReturnValue(undefined);
});

afterEach(() => {
  cleanup();
});

describe("sidebar Restart session item", () => {
  it("restarts a running session after dialog confirm", () => {
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    fireEvent.click(screen.getByTestId("restart-conversation"));

    expect(screen.getByRole("dialog")).toHaveTextContent("Restart session?");
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "It relaunches fresh, picking up configuration changes such as updated MCP servers",
    );
    // The confirm dialog gates the mutation — nothing fires on item click.
    expect(mocks.restart.mutate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Restart session" }));
    expect(mocks.restart.mutateAsync).toHaveBeenCalledTimes(1);
    expect(mocks.restart.mutateAsync.mock.calls[0][0]).toBe("conv_1");
    // The dialog closes immediately rather than blocking on the stop+relaunch.
    expect(screen.queryByTestId("restart-session-confirm")).toBeNull();
  });

  it("holds Stop and Restart disabled while a restart is in flight", () => {
    mocks.restartPending.mockReturnValue(true);
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    expect(screen.getByTestId("restart-conversation")).toHaveAttribute("data-disabled");
    expect(screen.getByTestId("stop-conversation")).toHaveAttribute("data-disabled");
    fireEvent.click(screen.getByTestId("restart-conversation"));
    expect(mocks.restart.mutateAsync).not.toHaveBeenCalled();
  });

  it("does not restart on cancel", () => {
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    fireEvent.click(screen.getByTestId("restart-conversation"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(mocks.restart.mutateAsync).not.toHaveBeenCalled();
  });

  it("is hidden when the runner is known offline (already stopped)", () => {
    // A restart stops first, so it applies only to a session that is running;
    // a stopped one has nothing to terminate.
    mocks.runnerOnline.mockReturnValue(false);
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    expect(screen.queryByTestId("restart-conversation")).toBeNull();
    expect(screen.queryByTestId("stop-conversation")).toBeNull();
  });

  it("is disabled for non-owners even on a stoppable session", async () => {
    // Owner-gated like Stop; a shared viewer (another user owns it) sees it
    // disabled. A non-owner session lives on the "Shared with me" tab, so
    // switch there before opening its kebab.
    mockConversations([{ ...HOST_SPAWNED, owner: "other@example.com" }]);
    renderSidebar();
    // Radix Tabs triggers activate on mousedown (primary button), not click.
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.click(screen.getByTestId("session-filter-shared"));
    openKebab();
    const item = screen.getByTestId("restart-conversation");
    expect(item).toHaveAttribute("data-disabled");
    // The disabled item's tooltip carries the reason; Radix opens on pointer movement.
    fireEvent.pointerEnter(item);
    fireEvent.pointerMove(item, { pointerType: "mouse" });
    expect(
      await screen.findByText("Only the session owner can restart this session", undefined, {
        timeout: 3000,
      }),
    ).toBeInTheDocument();
    expect(mocks.restart.mutateAsync).not.toHaveBeenCalled();
  });
});
