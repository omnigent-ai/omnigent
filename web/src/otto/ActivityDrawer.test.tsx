import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ChatPresentation } from "@/components/chat/assistantPresentation";
import type { ConversationItem } from "@/lib/conversationItems";
import type { Bubble } from "@/lib/renderItems";
import { OttoPage } from "@/pages/OttoPage";
import { type ActivityPage, listOttoActivity } from "./activityApi";
import {
  answerOttoPrompt,
  getOttoStatus,
  listNeedsYou,
  listOttoItems,
  listOttoPrompts,
  markOttoSeen,
  openOtto,
} from "./ottoApi";
import { renderWithOtto } from "./testUtils";
import type * as ActivityApiModule from "./activityApi";
import type * as OttoApiModule from "./ottoApi";

vi.mock("./activityApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ActivityApiModule>()),
  listOttoActivity: vi.fn(),
}));
vi.mock("./ottoApi", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoApiModule>()),
  getOttoStatus: vi.fn(),
  openOtto: vi.fn(),
  listOttoPrompts: vi.fn(),
  answerOttoPrompt: vi.fn(),
  listNeedsYou: vi.fn(),
  listOttoItems: vi.fn(),
  markOttoSeen: vi.fn(),
}));

// The session chat has its own tests; this stand-in shows one row with all of Otto's extras.
vi.mock("@/components/chat/FullSessionChat", () => ({
  FullSessionChat: ({ presentation }: { presentation?: ChatPresentation }) => (
    <div data-testid="session-chat">
      {presentation
        ?.responseExtras?.([
          { kind: "assistant", stableId: "row", itemIds: ["told"], items: [] } as unknown as Bubble,
        ])
        .get("row")}
    </div>
  ),
}));

const LEAD_THREAD: ActivityPage = {
  entries: [
    {
      seq: 3,
      id: "in-1",
      atMs: Date.now() - 60_000,
      kind: "message_in",
      threadId: "lead",
      counterpart: "web-app Lead",
      counterpartHref: "/c/lead-session",
      text: "Queued. It starts when the design is approved.",
      truncated: false,
      told: { status: "told", reason: "It answers what you asked me." },
      href: "/tickets/T-12",
    },
    {
      seq: 2,
      id: "out-1",
      atMs: Date.now() - 120_000,
      kind: "message_out",
      threadId: "lead",
      counterpart: "web-app Lead",
      counterpartHref: "/c/lead-session",
      text: "Please start the build once the owner approves.",
      truncated: true,
      told: null,
      href: null,
    },
    {
      seq: 1,
      id: "in-2",
      atMs: Date.now() - 300_000,
      kind: "message_in",
      threadId: "pe",
      counterpart: "Platform Engineer",
      counterpartHref: null,
      text: "The branch is ready for review.",
      truncated: false,
      told: { status: "not_told", reason: "Not worth a ping." },
      href: "/tickets/T-14",
    },
  ],
  nextBefore: null,
};

beforeEach(() => {
  vi.mocked(openOtto).mockImplementation(() => getOttoStatus());
  vi.mocked(listOttoPrompts).mockResolvedValue([]);
  vi.mocked(answerOttoPrompt).mockResolvedValue();
  vi.mocked(getOttoStatus).mockResolvedValue({
    sessionId: "otto-1",
    state: "ready",
    offlineReason: null,
    needsYouCount: 0,
    unread: false,
    unreadItemId: null,
    unreadPreview: null,
    firstRun: false,
  });
  vi.mocked(listNeedsYou).mockResolvedValue({ items: [], hasMore: false, dismissed: [] });
  vi.mocked(listOttoItems).mockResolvedValue([]);
  vi.mocked(markOttoSeen).mockResolvedValue();
  vi.mocked(listOttoActivity).mockResolvedValue(LEAD_THREAD);
});

afterEach(() => vi.clearAllMocks());

async function openActivity() {
  renderWithOtto(<OttoPage />, { path: "/otto" });
  fireEvent.click(await screen.findByRole("button", { name: "Activity" }));
  return screen.findByRole("dialog", { name: "Activity" });
}

describe("Otto's Activity", () => {
  it("groups exchanges by thread and says whether Otto told the person, and why", async () => {
    const drawer = await openActivity();
    const lead = await within(drawer).findByRole("region", { name: "Thread with web-app Lead" });
    const leadEntries = within(lead).getAllByTestId("activity-entry");
    expect(leadEntries.map((node) => node.textContent)).toEqual([
      expect.stringContaining("To web-app Lead"),
      expect.stringContaining("From web-app Lead"),
    ]);
    expect(within(lead).getByTestId("activity-told")).toHaveTextContent(
      "Told you: It answers what you asked me.",
    );
    expect(
      within(lead).getByText("Shortened here. The full message is in the session."),
    ).toBeInTheDocument();
    expect(within(lead).getByRole("link", { name: "Open session" })).toHaveAttribute(
      "href",
      "/c/lead-session",
    );
    expect(within(lead).getByRole("link", { name: "Open" })).toHaveAttribute(
      "href",
      "/tickets/T-12",
    );

    const engineer = within(drawer).getByRole("region", { name: "Thread with Platform Engineer" });
    expect(within(engineer).getByTestId("activity-told")).toHaveTextContent(
      "Didn't tell you: Not worth a ping.",
    );
  });

  it("asks the server for the chosen filter", async () => {
    const drawer = await openActivity();
    await within(drawer).findByRole("region", { name: "Thread with web-app Lead" });
    fireEvent.mouseDown(within(drawer).getByRole("tab", { name: "Notices" }));
    await waitFor(() =>
      expect(listOttoActivity).toHaveBeenCalledWith({ before: null, filter: "notices" }),
    );
  });

  it("loads older entries on request", async () => {
    vi.mocked(listOttoActivity)
      .mockResolvedValueOnce({ entries: LEAD_THREAD.entries.slice(0, 1), nextBefore: 3 })
      .mockResolvedValueOnce({ entries: LEAD_THREAD.entries.slice(1), nextBefore: null });
    const drawer = await openActivity();
    fireEvent.click(await within(drawer).findByRole("button", { name: "Load older" }));
    expect(
      await within(drawer).findByRole("region", { name: "Thread with Platform Engineer" }),
    ).toBeInTheDocument();
    expect(listOttoActivity).toHaveBeenLastCalledWith({ before: 3, filter: "all" });
    expect(within(drawer).queryByRole("button", { name: "Load older" })).toBeNull();
  });

  it("says so when there's nothing yet", async () => {
    vi.mocked(listOttoActivity).mockResolvedValue({ entries: [], nextBefore: null });
    const drawer = await openActivity();
    expect(await within(drawer).findByText(/Nothing yet/)).toBeInTheDocument();
  });

  it("offers a retry when it can't load", async () => {
    vi.mocked(listOttoActivity).mockRejectedValueOnce(new Error("500"));
    const drawer = await openActivity();
    const alert = await within(drawer).findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load Activity.");
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(
      await within(drawer).findByRole("region", { name: "Thread with web-app Lead" }),
    ).toBeInTheDocument();
  });

  it("opens at a counterpart's thread from a receipt line in the chat", async () => {
    vi.mocked(listOttoItems).mockResolvedValue([
      {
        id: "u",
        type: "message",
        response_id: "r",
        status: "completed",
        role: "user",
        content: [{ type: "input_text", text: "Ask the Lead" }],
      },
      {
        id: "told",
        type: "message",
        response_id: "r",
        status: "completed",
        role: "assistant",
        origin: "tell_person",
        content: [
          { type: "output_text", text: "The Lead replied." },
          { type: "receipt", direction: "to", label: "web-app Lead" },
        ],
      },
    ] as ConversationItem[]);
    renderWithOtto(<OttoPage />, { path: "/otto" });
    fireEvent.click(
      await screen.findByRole("button", { name: /Sent to web-app Lead\. Show in Activity/ }),
    );
    const drawer = await screen.findByRole("dialog", { name: "Activity" });
    const lead = await within(drawer).findByRole("region", { name: "Thread with web-app Lead" });
    expect(lead.className).toContain("ring-2");
  });
});
