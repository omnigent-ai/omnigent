import { renderSidebar } from "@/test/sidebarTestHelpers";
import { conversationPage } from "@/test/sidebarMockHelpers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));

// Tests for the sidebar kebab's "Stop session" item (moved here from the
// chat header). Contract: the item renders only for stoppable sessions
// (isSessionStoppable: host-spawned or claude-native) whose runner isn't
// known-offline, is owner-gated (disabled + tooltip for non-owners), and
// confirms through a dialog before firing the stop mutation. See
// ConversationRow in Sidebar.tsx.

import type * as RunnerHealthProviderModule from "@/hooks/RunnerHealthProvider";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as ToastModule from "@/components/ui/toast";

import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";

// Controllable stop mutation + runner-liveness lookup, declared via
// vi.hoisted so the vi.mock factories can reference them. The dialog reads
// isPending/isError on every render and reset() on open, so the stub
// carries the full mutation shape (not just mutate).
const mocks = vi.hoisted(() => ({
  stop: { mutate: vi.fn(), reset: vi.fn(), isPending: false, isError: false },
  runnerOnline: vi.fn<(id: string | undefined) => boolean | undefined>(() => undefined),
  hostOnline: vi.fn<() => boolean | undefined>(() => true),
  retrySession: vi.fn(),
  showToast: vi.fn(),
}));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useStopSession: () => mocks.stop,
  };
});

vi.mock("@/hooks/RunnerHealthProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof RunnerHealthProviderModule>()),
  useSessionRunnerOnline: (id: string | undefined) => mocks.runnerOnline(id),
  useSessionHostOnline: mocks.hostOnline,
  useRunnerHealthRegistration: () => new Map(),
}));

vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  retrySession: mocks.retrySession,
}));
vi.mock("@/components/ui/toast", async (importOriginal) => ({
  ...(await importOriginal<typeof ToastModule>()),
  showToast: mocks.showToast,
}));

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));
// Force a multi-user (non-local) server so the "Shared with me" tab renders —
// jsdom's default loopback origin would otherwise read as single-user and hide
// the tabs the shared-session row actions rely on.
vi.mock("@/lib/serverOrigin", () => ({ isCurrentServerLocal: () => false }));

import { type Conversation, useConversations } from "@/hooks/useConversations";
import { writeSessionFilter } from "@/lib/sessionFilterPreferences";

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
  writeSessionFilter("mine");
  mocks.stop.mutate.mockReset();
  mocks.stop.reset.mockReset();
  mocks.stop.isPending = false;
  mocks.runnerOnline.mockReset();
  mocks.runnerOnline.mockReturnValue(undefined);
  mocks.hostOnline.mockReset().mockReturnValue(true);
  mocks.retrySession.mockReset().mockResolvedValue({ queued: false, recovered: true });
  mocks.showToast.mockReset();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("sidebar Resume session item", () => {
  it.each([
    ["stopped", false, true, false, true],
    ["running", true, true, false, false],
    ["host offline", false, false, false, false],
    ["archived", false, true, true, false],
  ])("gates Resume for %s", (_name, runner, host, archived, visible) => {
    mocks.runnerOnline.mockReturnValue(runner);
    mocks.hostOnline.mockReturnValue(host);
    mockConversations([{ ...HOST_SPAWNED, archived }]);
    if (archived) writeSessionFilter("archived");
    renderSidebar();
    openKebab();
    expect(!!screen.queryByTestId("resume-conversation")).toBe(visible);
    if (visible) expect(screen.queryByTestId("stop-conversation")).toBeNull();
  });

  it("sends only a retry event, not a message", async () => {
    const actual = await vi.importActual<typeof SessionsApiModule>("@/lib/sessionsApi");
    mocks.retrySession.mockImplementationOnce(actual.retrySession);
    mocks.runnerOnline.mockReturnValue(false);
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    const fetchMock = vi.fn(
      async (_url: RequestInfo | URL, _init?: RequestInit) =>
        new Response(JSON.stringify({ queued: false, recovered: true }), { status: 202 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    fireEvent.click(screen.getByTestId("resume-conversation"));
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([url]) => String(url).includes("/v1/sessions/conv_1/events")),
      ).toBe(true),
    );
    const events = fetchMock.mock.calls
      .filter(([url]) => String(url).includes("/v1/sessions/conv_1/events"))
      .map(([, init]) => JSON.parse(String(init?.body)));
    expect(events).toEqual([{ type: "retry_session", data: {} }]);
  });

  it("prevents a second resume while the first is pending", async () => {
    let finish!: (result: { queued: boolean; recovered: boolean }) => void;
    mocks.retrySession.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    mocks.runnerOnline.mockReturnValue(false);
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    fireEvent.click(screen.getByTestId("resume-conversation"));
    openKebab();
    const item = screen.getByTestId("resume-conversation");
    expect(item).toHaveAttribute("data-disabled");
    fireEvent.click(item);
    expect(mocks.retrySession).toHaveBeenCalledOnce();
    finish({ queued: false, recovered: true });
    await waitFor(() => expect(item).not.toHaveAttribute("data-disabled"));
  });

  it.each([
    ["failed", new Error("host offline"), "Couldn't resume the session: host offline"],
    ["already connected", null, "The session is already connected."],
  ])("reports %s", async (_name, error, message) => {
    if (error) mocks.retrySession.mockRejectedValueOnce(error);
    else mocks.retrySession.mockResolvedValueOnce({ queued: false, recovered: false });
    mocks.runnerOnline.mockReturnValue(false);
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    fireEvent.click(screen.getByTestId("resume-conversation"));
    await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith(message));
  });

  it("disables Resume and explains why for a non-owner", async () => {
    mocks.runnerOnline.mockReturnValue(false);
    mockConversations([{ ...HOST_SPAWNED, owner: "other@example.com" }]);
    renderSidebar();
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.click(screen.getByTestId("session-filter-shared"));
    openKebab();
    const item = screen.getByTestId("resume-conversation");
    expect(item).toHaveAttribute("data-disabled");
    fireEvent.focus(item.parentElement!);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Only the session owner can resume this session",
    );
  });
});

describe("sidebar Stop session item", () => {
  it("stops a host-spawned session after dialog confirm", () => {
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    fireEvent.click(screen.getByTestId("stop-conversation"));

    expect(screen.getByRole("dialog")).toHaveTextContent(
      "stops its runner, including side chats running on it",
    );
    // The confirm dialog gates the mutation — nothing fires on item click.
    expect(mocks.stop.mutate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Stop session" }));
    expect(mocks.stop.mutate).toHaveBeenCalledTimes(1);
    // Failure: the dialog stopped a different row's session.
    expect(mocks.stop.mutate.mock.calls[0][0]).toBe("conv_1");
    // A failed stop reports via toast, not an in-dialog message, so the
    // mutation is given an onError handler.
    expect(typeof mocks.stop.mutate.mock.calls[0][1]?.onError).toBe("function");
    // The dialog closes immediately rather than blocking on the kill.
    expect(screen.queryByTestId("stop-session-confirm")).toBeNull();
  });

  it("closes the dialog immediately on confirm even while the stop is pending", () => {
    // The stop can take seconds. The dialog must not stay open (blocking the
    // rest of the sidebar) while it runs — it closes right away and the stop
    // continues in the background.
    mocks.stop.isPending = true;
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    fireEvent.click(screen.getByTestId("stop-conversation"));

    fireEvent.click(screen.getByRole("button", { name: "Stop session" }));
    expect(mocks.stop.mutate).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("stop-session-confirm")).toBeNull();
  });

  it("shows for a CLI-launched claude-native session (no host)", () => {
    // Regression guard: the wrapper label keeps the item without a host.
    mockConversations([
      {
        ...HOST_SPAWNED,
        host_id: undefined,
        runner_id: undefined,
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
      },
    ]);
    renderSidebar();
    openKebab();
    expect(screen.getByTestId("stop-conversation")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("stop-conversation"));
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "This terminates the running session for My Session. Conversation histories are kept.",
    );
    expect(screen.getByRole("dialog")).not.toHaveTextContent("stops its runner");
  });

  it("is hidden for a local in-process runner (runner_id, no host_id)", () => {
    // runner_id but no host_id → no kill path → hidden.
    mockConversations([{ ...HOST_SPAWNED, host_id: undefined }]);
    renderSidebar();
    openKebab();
    expect(screen.queryByTestId("stop-conversation")).toBeNull();
  });

  it("is hidden when the runner is known offline", () => {
    // The session is already stopped — no destructive control to offer.
    mocks.runnerOnline.mockReturnValue(false);
    mockConversations([HOST_SPAWNED]);
    renderSidebar();
    openKebab();
    expect(screen.queryByTestId("stop-conversation")).toBeNull();
  });

  it("is disabled for non-owners even on a stoppable session", () => {
    // Owner-gated server-side; a shared viewer (another user owns it) sees it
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
    const item = screen.getByTestId("stop-conversation");
    expect(item).toHaveAttribute("data-disabled");
  });
});
