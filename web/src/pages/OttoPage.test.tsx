import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import type { ConversationItem } from "@/lib/conversationItems";
import type { OttoPrompt } from "@/otto/ottoPrompts";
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

const tool = (name: string, args: unknown) =>
  ({
    id: `${name}-${JSON.stringify(args)}`,
    type: "function_call",
    response_id: "r",
    status: "completed",
    name,
    arguments: JSON.stringify(args),
    call_id: `call-${name}`,
  }) as ConversationItem;

beforeEach(() => {
  vi.mocked(openOtto).mockImplementation(() => getOttoStatus());
  vi.mocked(listOttoPrompts).mockResolvedValue([]);
  vi.mocked(answerOttoPrompt).mockResolvedValue();
  vi.mocked(getOttoStatus).mockResolvedValue(status());
  vi.mocked(listNeedsYou).mockResolvedValue({ items: [], hasMore: false });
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
    expect(screen.getAllByRole("textbox")).toEqual([screen.getByLabelText("Message Otto")]);

    fireEvent.click(within(greeting).getByRole("button", { name: "What I can and can't do" }));
    expect(greeting).toHaveTextContent("I never approve or sign off for you");

    fireEvent.click(within(greeting).getByRole("button", { name: "Start a project" }));
    expect(screen.getByLabelText("Message Otto")).toHaveValue("Start a project for ");

    fireEvent.click(within(greeting).getByRole("button", { name: "What needs me?" }));
    await waitFor(() => expect(sendToOtto).toHaveBeenCalledWith("otto-1", "What needs me?", []));
  });

  it("counts one visit when the page opens", async () => {
    renderWithOtto(<OttoPage />, { path: "/otto" });
    await screen.findByLabelText("Message Otto");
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
    expect(screen.getByLabelText("Message Otto")).toBeEnabled();
  });
});

describe("Otto's chat", () => {
  it("shows only what Otto tells the person from a background turn, with receipts and one status line", async () => {
    vi.mocked(listOttoItems).mockResolvedValue([
      text("user", "Ask the Lead to start the build."),
      tool("assistant_project_read", { project: "web-app" }),
      tool("assistant_send", { to: "web-app Lead", text: "Please start." }),
      text("assistant", "Done. I've asked the web-app Lead."),
      text("user", "You have new mail.", { is_meta: true }),
      tool("assistant_mail", {}),
      text("assistant", "Raw note: the Lead wants a confirmation."),
      tool("tell_person", {
        text: "The Lead replied: the build is queued.",
        refs: [{ direction: "from", label: "web-app Lead" }],
      }),
      {
        ...text("assistant", "The Lead replied: the build is queued."),
        content: [
          { type: "output_text", text: "The Lead replied: the build is queued." },
          { type: "receipt", direction: "from", label: "web-app Lead" },
        ],
      } as ConversationItem,
    ]);
    renderWithOtto(<OttoPage />, { path: "/otto" });

    expect(await screen.findByText("The Lead replied: the build is queued.")).toBeInTheDocument();
    expect(screen.getByText("Ask the Lead to start the build.")).toBeInTheDocument();
    expect(screen.queryByText(/Raw note/)).toBeNull();
    expect(screen.queryByText("You have new mail.")).toBeNull();
    expect(screen.getAllByTestId("otto-receipt").map((node) => node.textContent)).toEqual([
      "↳ Sent to web-app Lead",
      "↳ From web-app Lead",
    ]);

    const statusLine = screen.getByRole("button", { name: /Read web-app and 1 more/ });
    expect(statusLine).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(statusLine);
    expect(screen.getByText("Messaged web-app Lead")).toBeInTheDocument();
  });

  it("renders an ask-first card with in-app links", async () => {
    vi.mocked(listOttoItems).mockResolvedValue([
      text("user", "Start a project for the docs."),
      tool("assistant_propose", {
        kind: "ask_first",
        title: "Create project",
        fields: [{ label: "Name", value: "docs-refresh" }],
        actions: [{ label: "Review and create", href: "/c/otto-1" }],
      }),
    ]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const card = await screen.findByRole("region", { name: "Create project" });
    expect(card).toHaveTextContent("Nothing happens until you confirm.");
    expect(card).toHaveTextContent("docs-refresh");
    expect(within(card).getByRole("link", { name: "Review and create" })).toHaveAttribute(
      "href",
      "/c/otto-1",
    );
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

  it("keeps a chip's text in the box when sending fails", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ firstRun: true }));
    vi.mocked(sendToOtto).mockRejectedValue(new Error("offline"));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    fireEvent.click(await screen.findByRole("button", { name: "What needs me?" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Your message wasn't sent.");
    expect(screen.getByLabelText("Message Otto")).toHaveValue("What needs me?");
  });

  it("sends with Enter and clears the box", async () => {
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const box = await screen.findByLabelText("Message Otto");
    fireEvent.change(box, { target: { value: "Remind me Friday" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(sendToOtto).toHaveBeenCalledWith("otto-1", "Remind me Friday", []));
    await waitFor(() => expect(box).toHaveValue(""));
  });

  it("shows Otto working as soon as the person sends", async () => {
    vi.mocked(sendToOtto).mockReturnValue(new Promise(() => {}));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const box = await screen.findByLabelText("Message Otto");
    expect(screen.queryByTestId("working-indicator")).toBeNull();

    fireEvent.change(box, { target: { value: "What needs me?" } });
    fireEvent.keyDown(box, { key: "Enter" });

    expect(await screen.findByTestId("working-indicator")).toBeInTheDocument();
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
    renderWithOtto(<OttoPage />, { path: "/otto" });
    await screen.findByText("Hello.");
    expect(screen.getByTestId("otto-announcer")).toBeEmptyDOMElement();

    const box = screen.getByLabelText("Message Otto");
    fireEvent.change(box, { target: { value: "What needs me?" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() =>
      expect(screen.getByTestId("otto-announcer")).toHaveTextContent("Two things."),
    );
  });
});

describe("Needs you", () => {
  it("lists what needs the person with links straight to each item", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ needsYouCount: 1 }));
    vi.mocked(listNeedsYou).mockResolvedValue({ items: [needsYou("T-14")], hasMore: false });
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
    vi.mocked(listNeedsYou).mockResolvedValue({ items: [needsYou("T-14")], hasMore: false });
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
    vi.mocked(listNeedsYou).mockResolvedValue({ items: [needsYou("T-14")], hasMore: false });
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
    });
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const more = await screen.findByRole("button", { name: "+3 more" });
    expect(screen.getAllByTestId("needs-you-item")).toHaveLength(7);
    fireEvent.click(more);
    expect(screen.getAllByTestId("needs-you-item")).toHaveLength(10);
  });

  it("says more will come when the server capped the list", async () => {
    vi.mocked(listNeedsYou).mockResolvedValue({ items: [needsYou("T-14")], hasMore: true });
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
    await screen.findByText("Hello.");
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
    vi.mocked(listNeedsYou).mockResolvedValue({ items: [needsYou("T-14")], hasMore: false });
    renderWithOtto(<OttoPage />, { path: "/otto" });

    expect(screen.queryByRole("complementary", { name: "Needs you" })).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "1 needs you" }));
    const sheet = await screen.findByRole("dialog", { name: "Needs you" });
    expect(await within(sheet).findByRole("listitem", { name: "Choose T-14" })).toBeInTheDocument();
  });
});

describe("Otto's states", () => {
  it("shows an offline banner and keeps the box usable", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ state: "offline" }));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const banner = await screen.findByTestId("otto-offline");
    expect(banner).toHaveTextContent("Otto can't reach its computer.");
    expect(within(banner).getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.getByLabelText("Message Otto")).toBeEnabled();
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

describe("Ask-first cards", () => {
  const card: OttoPrompt = {
    elicitationId: "e1",
    title: "File ticket",
    action: "ticket_create",
    project: { id: "p1", name: "web-app" },
    fields: [
      { key: "title", label: "Title", value: "Fix the flaky login test" },
      { key: "labels", label: "Labels", value: ["kind: fix", "area: auth"] },
    ],
    items: [],
    requestedBy: "web-app Lead",
    exactRequest: '{\n  "title": "Fix the flaky login test"\n}',
    message: null,
  };

  it("shows everything the change will send before anything happens", async () => {
    vi.mocked(listOttoPrompts).mockResolvedValue([card]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const shown = await screen.findByRole("region", { name: "Ask first: File ticket" });
    expect(shown).toHaveTextContent("The web-app Lead asked me to do this.");
    expect(shown).toHaveTextContent("In web-app");
    expect(shown).toHaveTextContent("Fix the flaky login test");
    expect(shown).toHaveTextContent("• kind: fix");
    expect(shown).toHaveTextContent("• area: auth");
    expect(within(shown).getByText("Exact request")).toBeInTheDocument();
    expect(answerOttoPrompt).not.toHaveBeenCalled();
  });

  it("lists every session an archive covers", async () => {
    vi.mocked(listOttoPrompts).mockResolvedValue([
      {
        ...card,
        title: "Archive 2 sessions",
        action: "sessions_archive",
        project: null,
        fields: [],
        items: [
          { id: "s1", title: "Fix flaky test" },
          { id: "s2", title: "Old spike" },
        ],
      },
    ]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const shown = await screen.findByRole("region", { name: "Ask first: Archive 2 sessions" });
    expect(
      within(shown)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual(["Fix flaky test", "Old spike"]);
  });

  it("confirms through the person's approval route", async () => {
    vi.mocked(listOttoPrompts).mockResolvedValue([card]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const shown = await screen.findByRole("region", { name: "Ask first: File ticket" });
    fireEvent.click(within(shown).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(answerOttoPrompt).toHaveBeenCalledWith("otto-1", "e1", "accept"));
    expect(await within(shown).findByRole("status")).toHaveTextContent(
      "Confirmed. Otto is doing it now.",
    );
  });

  it("cancels, changing nothing", async () => {
    vi.mocked(listOttoPrompts).mockResolvedValue([card]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const shown = await screen.findByRole("region", { name: "Ask first: File ticket" });
    fireEvent.click(within(shown).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(answerOttoPrompt).toHaveBeenCalledWith("otto-1", "e1", "decline"));
    expect(await within(shown).findByRole("status")).toHaveTextContent(
      "Cancelled. Nothing changed.",
    );
  });

  it("cancels and hands the person the chat box to say what to change", async () => {
    vi.mocked(listOttoPrompts).mockResolvedValue([card]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const shown = await screen.findByRole("region", { name: "Ask first: File ticket" });
    fireEvent.click(within(shown).getByRole("button", { name: "Change…" }));
    await waitFor(() => expect(answerOttoPrompt).toHaveBeenCalledWith("otto-1", "e1", "decline"));
    expect(await within(shown).findByRole("status")).toHaveTextContent(
      "Cancelled. Tell Otto what to change.",
    );
    expect(screen.getByLabelText("Message Otto")).toHaveFocus();
  });

  it("offers no answer again once the server has dropped an answered card", async () => {
    vi.mocked(listOttoPrompts).mockResolvedValueOnce([card]).mockResolvedValue([]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const shown = await screen.findByRole("region", { name: "Ask first: File ticket" });
    fireEvent.click(within(shown).getByRole("button", { name: "Cancel" }));

    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "Ask first: File ticket" })).toBeNull(),
    );
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(answerOttoPrompt).toHaveBeenCalledTimes(1);
  });

  it("says when the answer couldn't be sent, and keeps the buttons", async () => {
    vi.mocked(listOttoPrompts).mockResolvedValue([card]);
    vi.mocked(answerOttoPrompt).mockRejectedValue(new Error("500"));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    const shown = await screen.findByRole("region", { name: "Ask first: File ticket" });
    fireEvent.click(within(shown).getByRole("button", { name: "Confirm" }));
    expect(await within(shown).findByRole("alert")).toHaveTextContent(
      "Couldn't send your answer. Try again.",
    );
    expect(within(shown).getByRole("button", { name: "Confirm" })).toBeEnabled();
  });

  it("reads out a card that arrives after the page opened", async () => {
    vi.mocked(listOttoPrompts).mockResolvedValueOnce([]).mockResolvedValue([card]);
    vi.mocked(getOttoStatus).mockResolvedValue(status({ state: "working" }));
    renderWithOtto(<OttoPage />, { path: "/otto" });
    await screen.findByLabelText("Message Otto");
    expect(screen.getByTestId("otto-announcer")).not.toHaveTextContent("Otto asks you to confirm");
    expect(
      await screen.findByRole("region", { name: "Ask first: File ticket" }, { timeout: 5_000 }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("otto-announcer")).toHaveTextContent(
      "Otto asks you to confirm: File ticket",
    );
  });
});
