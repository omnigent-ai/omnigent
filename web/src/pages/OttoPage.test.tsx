import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import type { ConversationItem } from "@/lib/conversationItems";
import {
  type NeedsYouItem,
  type OttoStatus,
  getOttoStatus,
  openOtto,
  listOttoPrompts,
  answerOttoPrompt,
  listNeedsYou,
  listOttoItems,
  markOttoOpened,
  markOttoSeen,
  sendToOtto,
  snoozeNeedsYou,
} from "@/otto/ottoApi";
import { ApiError } from "@/lib/sessionsApi";
import { useAppWindowFocused } from "@/lib/windowFocus";
import { renderWithOtto } from "@/otto/testUtils";
import { OttoPage } from "./OttoPage";
import type * as OttoApiModule from "@/otto/ottoApi";
import type * as ChatStoreModule from "@/store/chatStore";
import type { ChatPresentation } from "@/components/chat/assistantPresentation";
import { getSessionDraft } from "@/lib/sessionDrafts";

vi.mock("@/otto/ottoApi", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoApiModule>()),
  getOttoStatus: vi.fn(),
  openOtto: vi.fn(),
  listOttoPrompts: vi.fn(),
  answerOttoPrompt: vi.fn(),
  listNeedsYou: vi.fn(),
  listOttoItems: vi.fn(),
  markOttoOpened: vi.fn(),
  markOttoSeen: vi.fn(),
  sendToOtto: vi.fn(),
  snoozeNeedsYou: vi.fn(),
}));
vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: vi.fn(() => false) }));
// The session chat has its own tests; this stand-in shows what /otto hands it.
const chat = vi.hoisted(() => ({ props: null as null | Record<string, unknown> }));
vi.mock("@/components/chat/FullSessionChat", () => ({
  FullSessionChat: (props: { presentation?: ChatPresentation }) => {
    chat.props = props;
    return <div data-testid="session-chat">{props.presentation?.header?.(true)}</div>;
  },
}));
// The composer's session controls have their own tests; here Otto's session has no snapshot.
vi.mock("@/hooks/useSession", () => ({
  useSession: () => ({ session: null, isLoading: false, error: null }),
}));
vi.mock("@/store/chatStore", async (importOriginal) => ({
  ...(await importOriginal<typeof ChatStoreModule>()),
  ensureConversationStreamed: vi.fn(),
}));
vi.mock("@/lib/windowFocus", () => ({ useAppWindowFocused: vi.fn(() => true) }));

function status(overrides: Partial<OttoStatus> = {}): OttoStatus {
  return {
    sessionId: "otto-1",
    state: "ready",
    offlineReason: null,
    needsYouCount: 0,
    unread: false,
    unreadItemId: null,
    unreadPreview: null,
    firstRun: false,
    ...overrides,
  };
}

function needsYou(id: string, overrides: Partial<NeedsYouItem> = {}): NeedsYouItem {
  return {
    id,
    kind: "decision",
    title: `Choose ${id}`,
    where: "web-app · T-14",
    waitingSinceMs: Date.now() - 60 * 60 * 1000,
    why: "The Platform Engineer is blocked until you pick.",
    href: `/tickets/${id}`,
    refs: { ticketId: id, sessionId: null, elicitationId: null },
    ...overrides,
  };
}

const text = (role: "user" | "assistant", value: string, extra = {}) =>
  ({
    id: `${role}-${value}`,
    type: "message",
    response_id: "r",
    status: "completed",
    role,
    content: [{ type: role === "user" ? "input_text" : "output_text", text: value }],
    ...extra,
  }) as ConversationItem;

beforeEach(() => {
  vi.mocked(openOtto).mockImplementation(() => getOttoStatus());
  vi.mocked(listOttoPrompts).mockResolvedValue([]);
  vi.mocked(answerOttoPrompt).mockResolvedValue();
  vi.mocked(getOttoStatus).mockResolvedValue(status());
  vi.mocked(listNeedsYou).mockResolvedValue({ items: [], hasMore: false, dismissed: [] });
  vi.mocked(markOttoOpened).mockResolvedValue();
  vi.mocked(markOttoSeen).mockResolvedValue();
  vi.mocked(listOttoItems).mockResolvedValue([]);
  vi.mocked(sendToOtto).mockResolvedValue();
  vi.mocked(snoozeNeedsYou).mockResolvedValue();
});

afterEach(() => {
  vi.clearAllMocks();
  vi.mocked(useIsMobileViewport).mockReturnValue(false);
});

describe("Otto's first run", () => {
  it("greets the person with chips and only the message box, no setup form", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ firstRun: true, needsYouCount: 2 }));
    renderWithOtto(<OttoPage />, { path: "/otto" });

    const greeting = await screen.findByTestId("otto-greeting");
    expect(greeting).toHaveTextContent("Hi, I'm Otto.");
    expect(greeting).toHaveTextContent("2 things do right now, in Needs you.");
    expect(greeting).toHaveTextContent("In Ask mode, I check with you before I change things.");
    expect(greeting).not.toHaveTextContent("always ask");
    expect(screen.queryAllByRole("textbox")).toEqual([]);

    fireEvent.click(within(greeting).getByRole("button", { name: "What I can and can't do" }));
    expect(greeting).toHaveTextContent("In Auto, I make routine changes without asking.");
    expect(greeting).toHaveTextContent("Only when you ask me here, I give your sign-offs");
    expect(greeting).toHaveTextContent("I never take another agent's message as your OK");
    expect(greeting).not.toHaveTextContent("never approve or sign off");

    fireEvent.click(within(greeting).getByRole("button", { name: "Start a project" }));
    expect(getSessionDraft("otto-1")?.text).toBe("Start a project for ");

    fireEvent.click(within(greeting).getByRole("button", { name: "What needs me?" }));
    await waitFor(() => expect(sendToOtto).toHaveBeenCalledWith("otto-1", "What needs me?", []));
  });

  it("counts one visit when the page opens", async () => {
    renderWithOtto(<OttoPage />, { path: "/otto" });
    await screen.findByTestId("session-chat");
    expect(markOttoOpened).toHaveBeenCalledTimes(1);
  });

  it("creates Otto on the first visit by opening it once, then greets the person", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(
      status({ sessionId: null, state: "not_started", firstRun: true }),
    );
    vi.mocked(openOtto).mockResolvedValue(status({ firstRun: true }));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    expect(await screen.findByTestId("otto-greeting")).toBeInTheDocument();
    expect(openOtto).toHaveBeenCalledTimes(1);
  });

  it("offers a retry when opening Otto fails", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(
      status({ sessionId: null, state: "not_started", firstRun: true }),
    );
    vi.mocked(openOtto).mockRejectedValueOnce(new Error("500"));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    expect(await screen.findByRole("alert")).toHaveTextContent("Otto couldn't load.");
    vi.mocked(openOtto).mockResolvedValue(status({ firstRun: true }));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByTestId("otto-greeting")).toBeInTheDocument();
  });

  it("says it's getting ready while its session starts", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ firstRun: true, state: "starting" }));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    expect(await screen.findByText("Getting ready…")).toBeInTheDocument();
    expect(screen.getByTestId("session-chat")).toBeInTheDocument();
  });
});

describe("Otto's chat", () => {
  it("lays out like a session's chat: Otto's avatar centred on top, the greeting under it", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ firstRun: true }));
    renderWithOtto(<OttoPage />, { path: "/otto" });

    const header = await screen.findByTestId("otto-chat-header");
    expect(within(header).getByRole("img", { name: "Otto" })).toBeInTheDocument();
    expect(within(header).getByTestId("otto-greeting")).toBeInTheDocument();
    expect(chat.props).toMatchObject({ column: true });
    // No title row: the page heading is for screen readers, and Activity stays.
    expect(screen.getByRole("heading", { name: "Otto" })).toHaveClass("sr-only");
    expect(screen.getByTestId("otto-activity-button")).toBeInTheDocument();

    // Once there are messages, only the avatar stays on top.
    const presentation = chat.props?.presentation as ChatPresentation;
    cleanup();
    render(<div>{presentation.header?.(false)}</div>);
    expect(screen.getByRole("img", { name: "Otto" })).toBeInTheDocument();
    expect(screen.queryByTestId("otto-greeting")).toBeNull();
  });

  it("shows Otto working on its avatar", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ state: "working" }));
    renderWithOtto(<OttoPage />, { path: "/otto" });

    const avatar = within(await screen.findByTestId("otto-chat-header")).getByRole("img", {
      name: "Otto",
    });
    expect(avatar.querySelector("svg")).toHaveClass("otto-working");
  });

  it("shows Otto's session in the normal session chat, without workspace details", async () => {
    vi.mocked(listOttoItems).mockResolvedValue([
      text("user", "Hi"),
      text("user", "You have new mail.", { is_meta: true }),
      text("assistant", "Working note."),
      text("assistant", "The Lead replied.", { origin: "tell_person" }),
    ]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    await screen.findByTestId("session-chat");

    const shownPresentation = () => chat.props?.presentation as ChatPresentation | undefined;
    await waitFor(() =>
      expect(shownPresentation()?.hiddenItemIds?.has("assistant-Working note.")).toBe(true),
    );
    expect(chat.props).toMatchObject({
      sessionId: "otto-1",
      sessionComposer: true,
      workspaceDetails: false,
      hostReadOnly: true,
    });
    const presentation = chat.props?.presentation as ChatPresentation;
    expect(presentation.assistant?.name).toBe("Otto");
    expect(presentation.hiddenItemIds?.has("assistant-The Lead replied.")).toBe(false);
  });

  it("reads the chat again when Otto has a message it doesn't show yet", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(
      status({ unread: true, unreadItemId: "assistant-The Lead replied." }),
    );
    vi.mocked(listOttoItems)
      .mockResolvedValueOnce([text("user", "Hi"), text("assistant", "Hello.")])
      .mockResolvedValue([
        text("user", "Hi"),
        text("assistant", "Hello."),
        text("assistant", "The Lead replied."),
      ]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    await waitFor(() =>
      expect(screen.getByTestId("otto-announcer")).toHaveTextContent("The Lead replied."),
    );
    expect(listOttoItems).toHaveBeenCalledTimes(2);
  });

  it("says so when a starter chip's message isn't sent", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ firstRun: true }));
    vi.mocked(sendToOtto).mockRejectedValue(new Error("offline"));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    fireEvent.click(await screen.findByRole("button", { name: "What needs me?" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("That message wasn't sent.");
  });
});

describe("announcements", () => {
  it("reads out a new message from Otto, but not the old ones when the page opens", async () => {
    vi.mocked(listOttoItems)
      .mockResolvedValueOnce([text("user", "Hi"), text("assistant", "Hello.")])
      .mockResolvedValue([
        text("user", "Hi"),
        text("assistant", "Hello."),
        text("user", "What needs me?"),
        text("assistant", "Two things."),
      ]);
    const { queryClient } = renderWithOtto(<OttoPage />, { path: "/otto" });
    await waitFor(() => expect(listOttoItems).toHaveBeenCalledTimes(1));
    await screen.findByTestId("session-chat");
    expect(screen.getByTestId("otto-announcer")).toBeEmptyDOMElement();

    await queryClient.invalidateQueries({ queryKey: ["otto", "items"] });
    await waitFor(() =>
      expect(screen.getByTestId("otto-announcer")).toHaveTextContent("Two things."),
    );
  });
});

describe("Needs you", () => {
  it("lists what needs the person with links straight to each item", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ needsYouCount: 1 }));
    vi.mocked(listNeedsYou).mockResolvedValue({
      items: [needsYou("T-14")],
      hasMore: false,
      dismissed: [],
    });
    renderWithOtto(<OttoPage />, { path: "/otto" });

    const panel = await screen.findByRole("complementary", { name: "Needs you" });
    const item = await within(panel).findByRole("listitem", { name: "Choose T-14" });
    expect(item).toHaveTextContent("web-app · T-14 · 1h");
    expect(item).toHaveTextContent("The Platform Engineer is blocked until you pick.");
    expect(within(item).getByRole("link", { name: "Answer" })).toHaveAttribute(
      "href",
      "/tickets/T-14",
    );
  });

  it("snoozes an item for an hour", async () => {
    const user = userEvent.setup();
    vi.mocked(listNeedsYou).mockResolvedValue({
      items: [needsYou("T-14")],
      hasMore: false,
      dismissed: [],
    });
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const item = await screen.findByRole("listitem", { name: "Choose T-14" });
    await user.click(within(item).getByRole("button", { name: "Not now" }));
    await user.click(await screen.findByRole("menuitem", { name: "For an hour" }));
    await waitFor(() =>
      expect(snoozeNeedsYou).toHaveBeenCalledWith("T-14", expect.any(Date), "hour"),
    );
  });

  it("says so when too many items are already snoozed", async () => {
    const user = userEvent.setup();
    vi.mocked(listNeedsYou).mockResolvedValue({
      items: [needsYou("T-14")],
      hasMore: false,
      dismissed: [],
    });
    vi.mocked(snoozeNeedsYou).mockRejectedValue(
      new ApiError("Too many items are snoozed; let one come back first", 409, "conflict"),
    );
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const item = await screen.findByRole("listitem", { name: "Choose T-14" });
    await user.click(within(item).getByRole("button", { name: "Not now" }));
    await user.click(await screen.findByRole("menuitem", { name: "Until tomorrow" }));
    expect(await within(item).findByRole("alert")).toHaveTextContent(
      "Too many items are snoozed. Let one come back first.",
    );
  });

  it("shows seven items and offers the rest", async () => {
    vi.mocked(listNeedsYou).mockResolvedValue({
      items: Array.from({ length: 10 }, (_, index) => needsYou(`T-${index}`)),
      hasMore: false,
      dismissed: [],
    });
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const more = await screen.findByRole("button", { name: "+3 more" });
    expect(screen.getAllByTestId("needs-you-item")).toHaveLength(7);
    fireEvent.click(more);
    expect(screen.getAllByTestId("needs-you-item")).toHaveLength(10);
  });

  it("says more will come when the server capped the list", async () => {
    vi.mocked(listNeedsYou).mockResolvedValue({
      items: [needsYou("T-14")],
      hasMore: true,
      dismissed: [],
    });
    renderWithOtto(<OttoPage />, { path: "/otto" });
    expect(await screen.findByText("More will show here as you clear these.")).toBeInTheDocument();
  });

  it("clears Otto's unread dot once the chat has loaded", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ unread: true }));
    vi.mocked(listOttoItems).mockResolvedValue([text("user", "Hi"), text("assistant", "Hello.")]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    await waitFor(() =>
      expect(markOttoSeen).toHaveBeenCalledWith("assistant-Hello.", expect.anything()),
    );
  });

  it("leaves Otto's unread dot alone while the window isn't the one being looked at", async () => {
    vi.mocked(useAppWindowFocused).mockReturnValue(false);
    vi.mocked(getOttoStatus).mockResolvedValue(status({ unread: true }));
    vi.mocked(listOttoItems).mockResolvedValue([text("user", "Hi"), text("assistant", "Hello.")]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    await waitFor(() => expect(listOttoItems).toHaveBeenCalled());
    await screen.findByTestId("session-chat");
    expect(markOttoSeen).not.toHaveBeenCalled();
    vi.mocked(useAppWindowFocused).mockReturnValue(true);
  });

  it("says when nothing needs the person", async () => {
    renderWithOtto(<OttoPage />, { path: "/otto" });
    expect(await screen.findByText("Nothing needs you right now.")).toBeInTheDocument();
  });

  it("opens as a bottom sheet from a pill on a phone", async () => {
    vi.mocked(useIsMobileViewport).mockReturnValue(true);
    vi.mocked(getOttoStatus).mockResolvedValue(status({ needsYouCount: 1 }));
    vi.mocked(listNeedsYou).mockResolvedValue({
      items: [needsYou("T-14")],
      hasMore: false,
      dismissed: [],
    });
    renderWithOtto(<OttoPage />, { path: "/otto" });

    expect(screen.queryByRole("complementary", { name: "Needs you" })).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "1 needs you" }));
    const sheet = await screen.findByRole("dialog", { name: "Needs you" });
    expect(await within(sheet).findByRole("listitem", { name: "Choose T-14" })).toBeInTheDocument();
  });
});

describe("Otto's states", () => {
  it("shows an offline banner and keeps the chat", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ state: "offline" }));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const banner = await screen.findByTestId("otto-offline");
    expect(banner).toHaveTextContent("Otto can't reach its computer.");
    expect(within(banner).getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.getByTestId("session-chat")).toBeInTheDocument();
  });

  it("offers a retry when Otto can't load", async () => {
    vi.mocked(getOttoStatus).mockRejectedValueOnce(new Error("500"));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Otto couldn't load.");
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(await screen.findByTestId("otto-page")).toBeInTheDocument();
  });

  it("offers a retry when Needs you can't load", async () => {
    vi.mocked(listNeedsYou).mockRejectedValueOnce(new Error("500"));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const panel = await screen.findByRole("complementary", { name: "Needs you" });
    expect(await within(panel).findByRole("alert")).toHaveTextContent(
      "Couldn't load what needs you.",
    );
  });
});
