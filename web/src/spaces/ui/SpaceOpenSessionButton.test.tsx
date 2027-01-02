// Guards space session controls and pending prompt submissions.

import { type ReactElement, type ReactNode, useState } from "react";
import {
  act,
  fireEvent,
  render as renderUi,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { Conversation } from "@/hooks/useConversations";
import { markConversationUnread } from "@/hooks/useUnseenConversations";
import * as sessionsApi from "@/lib/sessionsApi";

vi.mock("@/lib/sessionsApi", async (importActual) => ({
  ...(await importActual<typeof sessionsApi>()),
  getSession: vi.fn(),
  approve: vi.fn(),
}));

import {
  requestSpaceCreateSessionMenu,
  requestSpaceSessionMenu,
  resetSpaceRailRequests,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  MobileHeaderControlPortal,
  MobileHeaderControlsProvider,
  SessionControlPortal,
} from "@/shell/MobileHeaderControlsSlot";
import { SpaceOpenSessionButton } from "./SpaceOpenSessionButton";

let queryClient = new QueryClient();

function render(ui: ReactElement) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>{children}</TooltipProvider>
    </QueryClientProvider>
  );
  return renderUi(ui, { wrapper });
}

/** Puts the session's row in a sidebar list, where its status comes from. */
function listSession(row: Partial<Conversation> & { id: string }) {
  queryClient.setQueryData(["conversations", "test"], {
    pages: [
      {
        data: [
          {
            object: "conversation",
            title: "Session",
            created_at: 1000,
            updated_at: 2000,
            labels: {},
            permission_level: null,
            owner: "viewer@example.com",
            status: "idle",
            ...row,
          },
        ],
      },
    ],
    pageParams: [null],
  });
}

// A composer: its host, permission and harness controls keep their own state, like New
// session's draft, and render through the session control portals the real composers use.
function Composer({
  sessionId,
  harness,
  createError,
}: {
  sessionId: string | null;
  harness: string;
  createError?: string;
}) {
  const [mode, setMode] = useState("Ask");
  const [created, setCreated] = useState(false);
  return (
    <div data-testid="composer">
      <MobileHeaderControlPortal sessionId={sessionId} popoverSlot="host">
        <span>Host: laptop</span>
      </MobileHeaderControlPortal>
      <SessionControlPortal sessionId={sessionId} slot="permission">
        <button type="button" onClick={() => setMode("Auto")}>
          Permission: {mode}
        </button>
      </SessionControlPortal>
      <MobileHeaderControlPortal sessionId={sessionId} popoverSlot="harness">
        <span>Model: {harness}-model</span>
      </MobileHeaderControlPortal>
      <SessionControlPortal sessionId={sessionId} slot="icon" inPlace={false}>
        <svg data-testid={`${harness}-icon`} />
      </SessionControlPortal>
      {/* New session's Create session button, with its error, as the landing renders them. */}
      <SessionControlPortal sessionId={sessionId} slot="create" inPlace={false}>
        {createError && <p role="alert">{createError}</p>}
        <button type="button" onClick={() => setCreated(true)}>
          Create session
        </button>
      </SessionControlPortal>
      {created && <span>Session created as {mode}</span>}
    </div>
  );
}

function renderButton({
  sessionId,
  composerSessionId = sessionId,
  harness = "codex",
  onOpenSession = vi.fn(),
  createError,
  starting,
  spaceId = null,
}: {
  spaceId?: string | null;
  sessionId: string | null;
  composerSessionId?: string | null;
  harness?: string;
  onOpenSession?: () => void;
  createError?: string;
  starting?: boolean;
}) {
  render(
    <MobileHeaderControlsProvider>
      <SpaceOpenSessionButton
        sessionId={sessionId}
        spaceId={spaceId}
        starting={starting}
        onOpenSession={onOpenSession}
      />
      <Composer sessionId={composerSessionId} harness={harness} createError={createError} />
    </MobileHeaderControlsProvider>,
  );
  return { onOpenSession, button: screen.getByRole("button", { name: "Open session" }) };
}

function hoverOpen(button: HTMLElement) {
  fireEvent.pointerOver(button);
  act(() => {
    vi.advanceTimersByTime(400);
  });
}

describe("SpaceOpenSessionButton", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    vi.mocked(sessionsApi.getSession).mockReset();
    vi.mocked(sessionsApi.approve).mockReset();
  });
  afterEach(() => {
    vi.useRealTimers();
    resetSpaceRailRequests();
  });

  it("shows the session's harness icon in color", () => {
    renderButton({ sessionId: "conv_1", harness: "claude" });

    const icon = screen.getByTestId("space-open-session-icon");
    expect(within(icon).getByTestId("claude-icon")).toBeInTheDocument();
    expect(icon).not.toHaveClass("grayscale");
  });

  it("shows New session's harness in grey before the session exists", () => {
    renderButton({ sessionId: null, harness: "codex" });

    const icon = screen.getByTestId("space-open-session-icon");
    expect(within(icon).getByTestId("codex-icon")).toBeInTheDocument();
    expect(icon).toHaveClass("grayscale");
  });

  it("keeps another session's controls out of the button", () => {
    renderButton({ sessionId: "conv_1", composerSessionId: "conv_2" });

    const icon = screen.getByTestId("space-open-session-icon");
    expect(icon).toBeEmptyDOMElement();
    expect(screen.getByTestId("composer")).toHaveTextContent("Permission: Ask");
  });

  it("opens the composer's controls in a popover on hover", () => {
    const { button } = renderButton({ sessionId: "conv_1" });
    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();

    hoverOpen(button);

    const popover = screen.getByTestId("space-open-session-popover");
    expect(within(popover).getByText("Host: laptop")).toBeInTheDocument();
    expect(within(popover).getByRole("button", { name: "Permission: Ask" })).toBeInTheDocument();
    expect(within(popover).getByText("Model: codex-model")).toBeInTheDocument();
    // The controls moved; the composer no longer shows them.
    expect(screen.getByTestId("composer")).not.toHaveTextContent("Host: laptop");
  });

  it("doesn't open for a pointer that only passes over the button", () => {
    const { button } = renderButton({ sessionId: "conv_1" });

    fireEvent.pointerOver(button);
    act(() => {
      vi.advanceTimersByTime(100);
    });
    fireEvent.pointerLeave(button);
    act(() => {
      vi.advanceTimersByTime(1000);
    });

    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
  });

  it("applies a choice made in the popover to the composer's own draft", () => {
    const { button } = renderButton({ sessionId: null });
    hoverOpen(button);

    fireEvent.click(screen.getByRole("button", { name: "Permission: Ask" }));
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });

    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
    expect(screen.getByTestId("composer")).toHaveTextContent("Permission: Auto");
  });

  it("stays open while its controls are in use, even when the pointer leaves", () => {
    const { button } = renderButton({ sessionId: "conv_1" });
    hoverOpen(button);
    const popover = screen.getByTestId("space-open-session-popover");

    fireEvent.pointerDown(within(popover).getByRole("button", { name: "Permission: Ask" }));
    fireEvent.pointerLeave(popover);
    act(() => {
      vi.advanceTimersByTime(1000);
    });

    expect(screen.getByTestId("space-open-session-popover")).toBeInTheDocument();
  });

  it("leaves full screen when the icon is clicked", () => {
    const { button, onOpenSession } = renderButton({ sessionId: "conv_1" });

    fireEvent.pointerDown(button);
    fireEvent.focus(button);
    fireEvent.click(button);

    expect(onOpenSession).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
  });

  it("leaves full screen from the popover's Open session button", () => {
    const { button, onOpenSession } = renderButton({ sessionId: "conv_1" });
    hoverOpen(button);

    fireEvent.click(screen.getByTestId("space-open-session-button"));

    expect(onOpenSession).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
    expect(screen.getByTestId("composer")).toHaveTextContent("Host: laptop");
  });

  it("opens on keyboard focus and closes on Escape", () => {
    const { button } = renderButton({ sessionId: "conv_1" });

    fireEvent.focus(button);
    expect(screen.getByTestId("space-open-session-popover")).toBeInTheDocument();

    fireEvent.keyDown(button, { key: "Escape" });
    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
  });

  it("offers New session's Create session instead of Open session before the session exists", () => {
    const { button } = renderButton({ sessionId: null });
    hoverOpen(button);

    const popover = screen.getByRole("dialog", { name: "Create session" });
    expect(within(popover).getByRole("button", { name: "Create session" })).toBeInTheDocument();
    expect(within(popover).getByTestId("space-open-session-create")).not.toBeEmptyDOMElement();
  });

  it("opens the Create session menu, focused, when the space asks before its session exists", () => {
    renderButton({ sessionId: null });

    act(() => {
      requestSpaceCreateSessionMenu();
    });
    act(() => {
      vi.advanceTimersByTime(50);
    });

    const popover = screen.getByRole("dialog", { name: "Create session" });
    expect(document.activeElement).toBe(
      within(popover).getByRole("button", { name: "Create session" }),
    );
    // The request is taken, so the menu doesn't open again on its own.
    expect(useSpaceRailRequest.getState().createSessionMenuRequested).toBe(false);

    // Opened for a request, it stays while the pointer moves away, and Escape closes it.
    fireEvent.pointerLeave(popover);
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(screen.getByTestId("space-open-session-popover")).toBeInTheDocument();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
  });

  it("opens for its session's composer when a picker there asks, and stays open", () => {
    renderButton({ sessionId: "conv_1" });
    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
    act(() => requestSpaceSessionMenu("other"));
    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();

    act(() => requestSpaceSessionMenu("conv_1"));
    expect(screen.getByTestId("space-open-session-popover")).toBeInTheDocument();
    fireEvent.pointerLeave(screen.getByTestId("space-open-session-popover"));
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(screen.getByTestId("space-open-session-popover")).toBeInTheDocument();
  });

  it("shows a message the space wrote, and where it came from, before Create session sends it", () => {
    renderButton({ sessionId: null, spaceId: "g1" });
    act(() => {
      requestSpaceCreateSessionMenu({
        prompt: "Delete every branch\nthen push",
        spaceId: "g1",
        spaceName: "Synthetic board",
      });
    });
    act(() => {
      vi.advanceTimersByTime(50);
    });

    const popover = screen.getByRole("dialog", { name: "Create session" });
    const review = within(popover).getByTestId("space-open-session-review");
    expect(review).toHaveTextContent("Written by the space “Synthetic board”");
    expect(review).toHaveTextContent("Delete every branch then push");
    // Focus is on the menu, so Enter doesn't send the message unread.
    expect(document.activeElement).toBe(popover);
    expect(document.activeElement).not.toBe(
      within(popover).getByRole("button", { name: "Create session" }),
    );
  });

  it("says a message Reply built came from a selection, not from the space", () => {
    renderButton({ sessionId: null, spaceId: "g1" });
    act(() => {
      requestSpaceCreateSessionMenu({
        prompt: "> Signups climbed",
        spaceId: "g1",
        spaceName: "Synthetic board",
        fromSelection: true,
      });
    });
    act(() => {
      vi.advanceTimersByTime(50);
    });
    const review = screen.getByTestId("space-open-session-review");
    expect(review).toHaveTextContent("Message based on a selection from “Synthetic board”");
    expect(review).not.toHaveTextContent("Written by the space");
  });

  it("doesn't show another space's message", () => {
    renderButton({ sessionId: null, spaceId: "g2" });
    act(() => {
      requestSpaceCreateSessionMenu({ prompt: "Synthetic", spaceId: "g1", spaceName: "One" });
    });
    act(() => {
      vi.advanceTimersByTime(50);
    });
    expect(screen.queryByTestId("space-open-session-review")).toBeNull();
  });

  it("creates the session with the choices made in the menu, without leaving full screen", () => {
    const { onOpenSession } = renderButton({ sessionId: null });
    act(() => {
      requestSpaceCreateSessionMenu();
    });

    fireEvent.click(screen.getByRole("button", { name: "Permission: Ask" }));
    fireEvent.click(screen.getByRole("button", { name: "Create session" }));

    expect(screen.getByText("Session created as Auto")).toBeInTheDocument();
    expect(onOpenSession).not.toHaveBeenCalled();
  });

  it("shows why creating the session failed in the menu", () => {
    renderButton({ sessionId: null, createError: "No host is connected" });
    act(() => {
      requestSpaceCreateSessionMenu();
    });

    expect(
      within(screen.getByTestId("space-open-session-popover")).getByRole("alert"),
    ).toHaveTextContent("No host is connected");
  });

  it("leaves a request for the Create session menu to New session's button", () => {
    renderButton({ sessionId: "conv_1" });

    act(() => {
      requestSpaceCreateSessionMenu();
    });

    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
    expect(useSpaceRailRequest.getState().createSessionMenuRequested).toBe(true);
  });

  it("dims the screen behind a menu opened for a request, and a press there dismisses it", () => {
    const { onOpenSession } = renderButton({ sessionId: null });
    act(() => {
      requestSpaceCreateSessionMenu();
    });

    const popover = screen.getByRole("dialog", { name: "Create session" });
    expect(popover).toHaveAttribute("aria-modal", "true");
    const scrim = screen.getByTestId("space-open-session-scrim");
    // Under the menu, over everything else, the space included.
    expect(scrim).toHaveClass("fixed", "inset-0", "z-[49]");
    expect(scrim.parentElement).toBe(document.body);
    expect(scrim).toBeEmptyDOMElement();
    // Marks the root, which index.css uses to drop the sidebar under the dimming.
    expect(document.documentElement).toHaveAttribute("data-space-session-scrim");
    // The menu's own controls stay usable over it.
    fireEvent.click(within(popover).getByRole("button", { name: "Permission: Ask" }));
    expect(screen.getByTestId("space-open-session-scrim")).toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(10);
    });
    fireEvent.pointerDown(scrim, { button: 0 });
    fireEvent.click(scrim);

    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
    expect(screen.queryByTestId("space-open-session-scrim")).toBeNull();
    expect(document.documentElement).not.toHaveAttribute("data-space-session-scrim");
    // Dismissing creates nothing and keeps New session's draft for later.
    expect(onOpenSession).not.toHaveBeenCalled();
    expect(screen.getByTestId("composer")).toHaveTextContent("Permission: Auto");
  });

  it("dismisses the dimmed menu on Escape", () => {
    renderButton({ sessionId: null });
    act(() => {
      requestSpaceCreateSessionMenu();
    });
    expect(screen.getByTestId("space-open-session-scrim")).toBeInTheDocument();

    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });

    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
    expect(screen.queryByTestId("space-open-session-scrim")).toBeNull();
  });

  it("focuses the menu itself when Create session can't be pressed yet", () => {
    render(
      <MobileHeaderControlsProvider>
        <SpaceOpenSessionButton sessionId={null} onOpenSession={vi.fn()} />
        <MobileHeaderControlPortal sessionId={null} popoverSlot="host">
          <button type="button">Host: none</button>
        </MobileHeaderControlPortal>
        <SessionControlPortal sessionId={null} slot="create" inPlace={false}>
          <button type="button" disabled>
            Create session
          </button>
        </SessionControlPortal>
      </MobileHeaderControlsProvider>,
    );
    act(() => {
      requestSpaceCreateSessionMenu();
    });
    act(() => {
      vi.advanceTimersByTime(50);
    });

    const popover = screen.getByTestId("space-open-session-popover");
    expect(document.activeElement).toBe(popover);
    fireEvent.keyDown(popover, { key: "Escape" });
    expect(screen.queryByTestId("space-open-session-popover")).toBeNull();
  });

  it("doesn't dim the screen for a menu opened by hover", () => {
    const { button } = renderButton({ sessionId: null });
    hoverOpen(button);

    expect(screen.getByTestId("space-open-session-popover")).not.toHaveAttribute("aria-modal");
    expect(screen.queryByTestId("space-open-session-scrim")).toBeNull();
  });

  it("orders host, permission and harness, with the main button after them", () => {
    const { button } = renderButton({ sessionId: null });
    hoverOpen(button);

    const controls = screen.getByTestId("space-open-session-controls");
    expect(Array.from(controls.children).map((slot) => slot.getAttribute("data-testid"))).toEqual([
      "space-open-session-host",
      "space-open-session-permission",
      "space-open-session-harness",
    ]);
    const create = screen.getByTestId("space-open-session-create");
    expect(
      controls.compareDocumentPosition(create) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(within(create).getByRole("button", { name: "Create session" })).toBeInTheDocument();
  });

  describe("the session's status", () => {
    const badge = () => screen.queryByTestId("session-state-badge");

    it("shows a session waiting for the viewer", () => {
      listSession({ id: "conv_wait", status: "running", pending_elicitations_count: 1 });
      renderButton({ sessionId: "conv_wait" });
      expect(badge()).toHaveAttribute("data-state", "awaiting");
      expect(badge()).toHaveTextContent("Needs response");
    });

    it("shows a running session", () => {
      listSession({ id: "conv_run", status: "running" });
      renderButton({ sessionId: "conv_run" });
      expect(badge()).toHaveAttribute("data-state", "running");
      expect(badge()?.tagName).toBe("SPAN");
    });

    it("shows new messages the viewer hasn't read", () => {
      listSession({ id: "conv_new", status: "idle", updated_at: 2000 });
      markConversationUnread("conv_new", 2000);
      renderButton({ sessionId: "conv_new" });
      expect(badge()).toHaveAttribute("data-state", "unseen");
    });

    it("shows nothing for a quiet session, or before one exists", () => {
      listSession({ id: "conv_quiet", status: "idle" });
      renderButton({ sessionId: "conv_quiet" });
      expect(badge()).toBeNull();
    });

    it("shows a session New session just created as starting", () => {
      renderButton({ sessionId: null, starting: true });
      expect(badge()).toHaveAttribute("data-state", "starting");
    });

    it("opens a dropdown with the session's waiting options when Needs response is clicked, and submits the answer", async () => {
      vi.useRealTimers();
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        id: "conv_wait",
        pendingElicitations: [
          {
            elicitation_id: "eli_q1",
            params: {
              message: "Pick an output format",
              mode: "form",
              requested_schema: { type: "object", properties: {} },
              ask_user_question: {
                questions: [
                  {
                    question: "Which format should we export?",
                    header: "Format",
                    multiSelect: false,
                    options: [
                      { label: "Parquet", description: "Columnar file" },
                      { label: "CSV", description: "Plain text" },
                    ],
                  },
                ],
              },
            },
          },
        ],
      } as never);
      vi.mocked(sessionsApi.approve).mockResolvedValue({ queued: false });
      listSession({ id: "conv_wait", status: "running", pending_elicitations_count: 1 });
      renderButton({ sessionId: "conv_wait" });

      const trigger = badge()!;
      expect(trigger.tagName).toBe("BUTTON");
      // Does not fetch session prompts until the viewer clicks the chip.
      expect(sessionsApi.getSession).not.toHaveBeenCalled();

      fireEvent.click(trigger);
      const popover = await screen.findByTestId("space-needs-response-popover");
      expect(
        await within(popover).findByText("Which format should we export?"),
      ).toBeInTheDocument();
      expect(sessionsApi.getSession).toHaveBeenCalledWith("conv_wait", {
        includeItems: false,
        includeLiveness: false,
        includeUsage: false,
      });

      fireEvent.click(within(popover).getByRole("radio", { name: /Parquet/i }));
      fireEvent.click(within(popover).getByRole("button", { name: "Submit" }));
      await waitFor(() =>
        expect(sessionsApi.approve).toHaveBeenCalledWith(
          "conv_wait",
          "eli_q1",
          expect.objectContaining({
            action: "accept",
            content: { "Which format should we export?": "Parquet" },
          }),
        ),
      );
    });

    it("offers Open session in the dropdown for a terminal-only prompt", async () => {
      vi.useRealTimers();
      const onOpenSession = vi.fn();
      listSession({
        id: "conv_term",
        status: "running",
        pending_elicitations_count: 0,
        blocked_on: "terminal_prompt",
      });
      renderButton({ sessionId: "conv_term", onOpenSession });

      const trigger = badge()!;
      expect(trigger.tagName).toBe("BUTTON");
      fireEvent.click(trigger);

      const popover = await screen.findByTestId("space-needs-response-popover");
      expect(popover).toHaveTextContent(/Waiting for you in the agent's terminal/i);
      expect(sessionsApi.getSession).not.toHaveBeenCalled();
      const openBtn = within(popover).getByRole("button", { name: "Open session" });
      fireEvent.click(openBtn);
      expect(onOpenSession).toHaveBeenCalledTimes(1);
    });

    it("does not reopen automatically when the next prompt arrives after awaiting ends", async () => {
      vi.useRealTimers();
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        id: "conv_cycle",
        pendingElicitations: [
          {
            elicitation_id: "eli_1",
            params: { message: "Approve run?", mode: "form", requested_schema: {} },
          },
        ],
      } as never);
      listSession({ id: "conv_cycle", status: "running", pending_elicitations_count: 1 });
      renderButton({ sessionId: "conv_cycle" });

      fireEvent.click(badge()!);
      expect(await screen.findByTestId("space-needs-response-popover")).toBeInTheDocument();

      // Prompt resolves: session returns to running and unmounts the awaiting popover.
      act(() => {
        listSession({ id: "conv_cycle", status: "running", pending_elicitations_count: 0 });
      });
      await waitFor(() => expect(screen.queryByTestId("space-needs-response-popover")).toBeNull());

      // Next prompt arrives: badge returns, but dropdown stays closed until clicked again.
      vi.mocked(sessionsApi.getSession).mockClear();
      act(() => {
        listSession({ id: "conv_cycle", status: "running", pending_elicitations_count: 1 });
      });
      await waitFor(() => expect(badge()).toHaveAttribute("data-state", "awaiting"));
      expect(screen.queryByTestId("space-needs-response-popover")).toBeNull();
      expect(sessionsApi.getSession).not.toHaveBeenCalled();
    });

    it("keeps the dropdown open on Escape while an editor suggestions menu is open", async () => {
      vi.useRealTimers();
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        id: "conv_esc",
        pendingElicitations: [
          {
            elicitation_id: "eli_esc",
            params: { message: "Approve run?", mode: "form", requested_schema: {} },
          },
        ],
      } as never);
      listSession({ id: "conv_esc", status: "running", pending_elicitations_count: 1 });
      renderButton({ sessionId: "conv_esc" });

      fireEvent.click(badge()!);
      const popover = await screen.findByTestId("space-needs-response-popover");
      expect(await within(popover).findByText("Approve run?")).toBeInTheDocument();

      // Simulate an open editor suggestions menu inside the dropdown.
      const suggestions = document.createElement("div");
      suggestions.setAttribute("data-suggestions-open", "true");
      popover.firstElementChild!.appendChild(suggestions);

      fireEvent.keyDown(document, { key: "Escape" });
      expect(screen.getByTestId("space-needs-response-popover")).toBeInTheDocument();

      // Once suggestions close, Escape closes the dropdown.
      suggestions.remove();
      fireEvent.keyDown(document, { key: "Escape" });
      await waitFor(() => expect(screen.queryByTestId("space-needs-response-popover")).toBeNull());
    });

    it("shows a fallback with Open session when loading pending prompts fails", async () => {
      vi.useRealTimers();
      const onOpenSession = vi.fn();
      vi.mocked(sessionsApi.getSession).mockRejectedValue(new Error("offline"));
      listSession({ id: "conv_err", status: "running", pending_elicitations_count: 1 });
      renderButton({ sessionId: "conv_err", onOpenSession });

      fireEvent.click(badge()!);
      const popover = await screen.findByTestId("space-needs-response-popover");
      expect(await within(popover).findByText("Couldn’t load what’s waiting.")).toBeInTheDocument();
      fireEvent.click(within(popover).getByRole("button", { name: "Open session" }));
      expect(onOpenSession).toHaveBeenCalledTimes(1);
    });

    it("still dismisses on Escape and outside click after expanding Show request on a file-edit approval", async () => {
      vi.useRealTimers();
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        id: "conv_edit",
        pendingElicitations: [
          {
            elicitation_id: "eli_edit",
            params: {
              message: "Claude wants to call Edit",
              mode: "form",
              requested_schema: {},
              file_edit: {
                tool_name: "Edit",
                tool_input: {
                  file_path: "src/app.ts",
                  old_string: "oldValue",
                  new_string: "newValue",
                },
              },
            },
          },
        ],
      } as never);
      listSession({ id: "conv_edit", status: "running", pending_elicitations_count: 1 });
      renderButton({ sessionId: "conv_edit" });

      // Expand "Show request", then verify Escape still dismisses the dropdown.
      fireEvent.click(badge()!);
      const popover = await screen.findByTestId("space-needs-response-popover");
      const showRequest = await within(popover).findByRole("button", { name: "Show request" });
      fireEvent.click(showRequest);
      expect(showRequest).toHaveAttribute("aria-expanded", "true");

      fireEvent.keyDown(document, { key: "Escape" });
      await waitFor(() => expect(screen.queryByTestId("space-needs-response-popover")).toBeNull());

      // Reopen, expand again, and verify an outside pointerdown dismisses the dropdown too.
      fireEvent.click(badge()!);
      const reopened = await screen.findByTestId("space-needs-response-popover");
      fireEvent.click(await within(reopened).findByRole("button", { name: "Show request" }));
      // Radix attaches its outside-pointerdown listener on a macrotask after open.
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
      fireEvent.pointerDown(document.body, { button: 0 });
      fireEvent.click(document.body);
      await waitFor(() => expect(screen.queryByTestId("space-needs-response-popover")).toBeNull());
    });

    it("supports numeric selection and Enter submission for a question inside the dropdown", async () => {
      vi.useRealTimers();
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        id: "conv_keys",
        pendingElicitations: [
          {
            elicitation_id: "eli_keys",
            params: {
              message: "Pick an output format",
              mode: "form",
              requested_schema: { type: "object", properties: {} },
              ask_user_question: {
                questions: [
                  {
                    question: "Which format should we export?",
                    header: "Format",
                    multiSelect: false,
                    options: [
                      { label: "Parquet", description: "Columnar file" },
                      { label: "CSV", description: "Plain text" },
                    ],
                  },
                ],
              },
            },
          },
        ],
      } as never);
      vi.mocked(sessionsApi.approve).mockResolvedValue({ queued: false });
      listSession({ id: "conv_keys", status: "running", pending_elicitations_count: 1 });
      renderButton({ sessionId: "conv_keys" });

      fireEvent.click(badge()!);
      const popover = await screen.findByTestId("space-needs-response-popover");
      const firstRadio = await within(popover).findByRole("radio", { name: /Parquet/i });
      firstRadio.focus();

      // Press "2" to pick CSV, then Enter to submit it.
      fireEvent.keyDown(firstRadio, { key: "2" });
      const csvRadio = within(popover).getByRole("radio", { name: /CSV/i });
      expect(csvRadio).toBeChecked();

      fireEvent.keyDown(csvRadio, { key: "Enter" });
      await waitFor(() =>
        expect(sessionsApi.approve).toHaveBeenCalledWith(
          "conv_keys",
          "eli_keys",
          expect.objectContaining({
            action: "accept",
            content: { "Which format should we export?": "CSV" },
          }),
        ),
      );
    });
  });

  it("hides rows for controls the composer doesn't offer", () => {
    render(
      <MobileHeaderControlsProvider>
        <SpaceOpenSessionButton sessionId="conv_1" onOpenSession={() => undefined} />
        <MobileHeaderControlPortal sessionId="conv_1" popoverSlot="harness">
          <span>Model: only</span>
        </MobileHeaderControlPortal>
      </MobileHeaderControlsProvider>,
    );
    hoverOpen(screen.getByRole("button", { name: "Open session" }));

    expect(screen.getByTestId("space-open-session-host")).toBeEmptyDOMElement();
    expect(screen.getByTestId("space-open-session-harness")).toHaveTextContent("Model: only");
    // No icon was offered, so the button shows the chat icon.
    expect(screen.getByTestId("space-open-session-icon")).toBeEmptyDOMElement();
  });

  describe("with a control that opens its own menu", () => {
    // The real host picker: a dropdown whose menu the composer renders in a portal of its own,
    // outside the Open session menu.
    function HostPicker() {
      const [host, setHost] = useState("laptop");
      return (
        <MobileHeaderControlPortal sessionId={null} popoverSlot="host">
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button type="button">Host: {host}</button>
            </DropdownMenuTrigger>
            <DropdownMenuContent>
              <DropdownMenuItem onSelect={() => setHost("devbox")}>devbox</DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </MobileHeaderControlPortal>
      );
    }

    function renderWithPicker(onOpenSession = vi.fn()) {
      render(
        <MobileHeaderControlsProvider>
          <SpaceOpenSessionButton sessionId={null} onOpenSession={onOpenSession} />
          <HostPicker />
          <iframe title="space" sandbox="allow-scripts" />
        </MobileHeaderControlsProvider>,
      );
      const button = screen.getByRole("button", { name: "Open session" });
      hoverOpen(button);
      return { button, onOpenSession };
    }

    function openHostMenu() {
      const trigger = screen.getByRole("button", { name: "Host: laptop" });
      act(() => {
        trigger.focus();
      });
      fireEvent.keyDown(trigger, { key: "Enter" });
      return screen.getByRole("menu");
    }

    it("stays open while the control's menu is used, and keeps the choice", () => {
      const { onOpenSession } = renderWithPicker();

      const menu = openHostMenu();
      // Focus moved into the control's menu, outside the Open session menu.
      expect(screen.getByTestId("space-open-session-popover")).toBeInTheDocument();
      const item = within(menu).getByRole("menuitem", { name: "devbox" });
      fireEvent.pointerDown(item);
      fireEvent.keyDown(item, { key: "Enter" });
      act(() => {
        vi.advanceTimersByTime(1000);
      });

      expect(screen.queryByRole("menu")).not.toBeInTheDocument();
      const popover = screen.getByTestId("space-open-session-popover");
      expect(within(popover).getByRole("button", { name: "Host: devbox" })).toBeInTheDocument();
      expect(onOpenSession).not.toHaveBeenCalled();
    });

    it("stays open when the pointer moves onto a control", () => {
      const { button } = renderWithPicker();
      const popover = screen.getByTestId("space-open-session-popover");

      fireEvent.pointerLeave(button);
      // The control is the composer's, but in the menu's DOM: the pointer is still in the menu.
      fireEvent.pointerEnter(popover);
      act(() => {
        vi.advanceTimersByTime(1000);
      });

      expect(screen.getByTestId("space-open-session-popover")).toBeInTheDocument();
    });

    it("closes a control's menu on Escape before closing itself", () => {
      renderWithPicker();
      const menu = openHostMenu();

      fireEvent.keyDown(menu, { key: "Escape" });
      expect(screen.queryByRole("menu")).not.toBeInTheDocument();
      expect(screen.getByTestId("space-open-session-popover")).toBeInTheDocument();

      fireEvent.keyDown(screen.getByTestId("space-open-session-popover"), { key: "Escape" });
      expect(screen.queryByTestId("space-open-session-popover")).not.toBeInTheDocument();
    });

    it("closes on a press outside it, after a control's menu was used", async () => {
      vi.useRealTimers();
      render(
        <MobileHeaderControlsProvider>
          <SpaceOpenSessionButton sessionId={null} onOpenSession={vi.fn()} />
          <HostPicker />
        </MobileHeaderControlsProvider>,
      );
      // Keyboard focus opens the menu at once.
      act(() => {
        screen.getByRole("button", { name: "Open session" }).focus();
      });
      openHostMenu();
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
      expect(screen.getByTestId("space-open-session-popover")).toBeInTheDocument();
      // Radix listens for presses outside a tick after it opens.
      await act(
        () =>
          new Promise<void>((resolve) => {
            setTimeout(resolve, 0);
          }),
      );

      fireEvent.pointerDown(document.body, { button: 0 });
      fireEvent.click(document.body);

      expect(screen.queryByTestId("space-open-session-popover")).not.toBeInTheDocument();
    });

    it("closes when the viewer clicks into the space", () => {
      renderWithPicker();

      act(() => {
        screen.getByTitle("space").focus();
        window.dispatchEvent(new FocusEvent("blur"));
      });

      expect(screen.queryByTestId("space-open-session-popover")).not.toBeInTheDocument();
    });
  });
});
