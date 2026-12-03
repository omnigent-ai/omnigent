import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { Conversation } from "@/hooks/useConversations";
import { markConversationUnread } from "@/hooks/useUnseenConversations";
import { fetchLastAssistantMessage } from "@/lib/lastAssistantText";
import type * as LastAssistantText from "@/lib/lastAssistantText";
import { statusBucket } from "@/shell/sidebarNav";
import { KanbanCardBody } from "./ProjectKanbanBoard";
import { kanbanColumns } from "./projectKanban";

vi.mock("@/lib/lastAssistantText", async (importOriginal) => ({
  ...(await importOriginal<typeof LastAssistantText>()),
  fetchLastAssistantMessage: vi.fn(async () => null),
}));

afterEach(cleanup);

const family = { id: "family", representative_id: "head", pinned: false };
const session = (id: string, title: string, fields: Partial<Conversation>) =>
  ({
    id,
    title,
    created_at: 1,
    family,
    labels: { "omnigent.last_task_error_at": String(fields.updated_at) },
    ...fields,
  }) as Conversation;
const columnOf = (c: Conversation) => statusBucket(c, false, false);

function renderCard(...members: Conversation[]) {
  const card = [...kanbanColumns(members, columnOf).values()].flat()[0];
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TooltipProvider>
        <KanbanCardBody card={card} />
      </TooltipProvider>
    </QueryClientProvider>,
  );
  return card;
}

describe("KanbanCardBody", () => {
  it("shows timestamp, harness, and environment in the footer without sidebar metadata enabled", () => {
    renderCard(
      session("head", "Plan the work", {
        status: "idle",
        updated_at: 100,
        agent_name: "assistant",
      }),
    );
    const metadata = screen.getByTestId("kanban-card-metadata");
    expect(within(metadata).getByTestId("kanban-card-updated")).not.toBeEmptyDOMElement();
    expect(within(metadata).getByRole("img", { name: "assistant harness" })).toBeVisible();
    expect(within(metadata).getByRole("img", { name: "Local machine environment" })).toBeVisible();
  });

  it("names the nested session that put the card in Needs attention", () => {
    const card = renderCard(
      session("head", "Plan the rollout", { status: "idle", updated_at: 100 }),
      session("nested", "Worker that failed to start", { status: "failed", updated_at: 200 }),
    );
    expect(card.column).toBe("Needs attention");
    expect(screen.getByTestId("kanban-card-nested")).toHaveTextContent("1 nested");
    const note = screen.getByTestId("kanban-card-nested-attention");
    expect(note).toHaveTextContent("1 failed");
    expect(note.querySelector("[title]")).toHaveAttribute("title", "Worker that failed to start");
  });

  it("shows no note once the failure is older than the family's latest activity", () => {
    const card = renderCard(
      session("head", "Draft the summary", { status: "idle", updated_at: 200 }),
      session("nested", "Earlier worker that failed", { status: "failed", updated_at: 100 }),
    );
    expect(card.column).toBe("Done");
    expect(screen.getByTestId("kanban-card-nested")).toHaveTextContent("1 nested");
    expect(screen.queryByTestId("kanban-card-nested-attention")).toBeNull();
  });

  it("shows the last response on working cards, with the working dot in the unread dot's slot", async () => {
    vi.mocked(fetchLastAssistantMessage).mockResolvedValueOnce(
      "Fixed the flaky ordering test. Two more suites remain green.",
    );
    renderCard(session("head", "Ship the fix", { status: "running", updated_at: 100 }));
    expect(await screen.findByTestId("kanban-card-response")).toHaveTextContent(
      "Fixed the flaky ordering test.",
    );
    const dot = screen.getByRole("img", { name: "Session running" });
    // The unread dot's slot: the state-badge span beside the title in the header row.
    const slot = dot.parentElement!;
    expect(slot).toHaveClass("shrink-0");
    expect(screen.getByText("Ship the fix").parentElement).toContainElement(slot);
    expect(screen.queryByRole("status", { name: "Working" })).toBeNull();
  });

  it("shows the last response on needs-attention cards", async () => {
    vi.mocked(fetchLastAssistantMessage).mockResolvedValueOnce(
      "The staging deploy needs a database approval.",
    );
    const card = renderCard(
      session("head", "Approve the deploy", {
        status: "running",
        updated_at: 100,
        pending_elicitations_count: 1,
      }),
    );
    expect(card.column).toBe("Needs attention");
    expect(await screen.findByTestId("kanban-card-response")).toHaveTextContent(
      "The staging deploy needs a database approval.",
    );
    expect(screen.getByRole("img", { name: "1 approval prompt waiting" })).toBeVisible();
  });

  const laneCases = [
    {
      lane: "Working",
      session: { id: "lane-working", status: "running", updated_at: 100 },
      badge: "Session running",
      markUnread: false,
    },
    {
      lane: "Needs attention",
      session: {
        id: "lane-awaiting",
        status: "running",
        updated_at: 100,
        pending_elicitations_count: 1,
      },
      badge: "1 approval prompt waiting",
      markUnread: false,
    },
    {
      lane: "Needs attention",
      session: { id: "lane-failed", status: "failed", updated_at: 100 },
      badge: "Latest message is an error",
      markUnread: false,
    },
    {
      lane: "Unread",
      session: { id: "lane-unread", status: "idle", updated_at: 100 },
      badge: "New messages",
      markUnread: true,
    },
    {
      lane: "Done",
      session: { id: "lane-done", status: "idle", updated_at: 100 },
      badge: null,
      markUnread: false,
    },
  ] as const;

  it.each(laneCases)(
    "shows the last response on $lane cards and asks the session for it",
    async ({ session: cardSession, badge, markUnread }) => {
      if (markUnread) markConversationUnread(cardSession.id, cardSession.updated_at);
      vi.mocked(fetchLastAssistantMessage).mockResolvedValue("Found the stale status check.");
      renderCard(session(cardSession.id, "Triage the report", cardSession));
      expect(await screen.findByTestId("kanban-card-response")).toHaveTextContent(
        "Found the stale status check.",
      );
      expect(fetchLastAssistantMessage).toHaveBeenCalledWith(cardSession.id);
      if (badge === null) {
        expect(screen.queryByTestId("session-state-badge")).toBeNull();
      } else {
        expect(screen.getByRole("img", { name: badge })).toBeVisible();
      }
    },
  );

  it("renders the unread and working dots in the same header slot", () => {
    const badgeSlot = (badgeLabel: string, title: string) => {
      const dot = screen.getByRole("img", { name: badgeLabel });
      const slot = dot.parentElement as HTMLElement;
      const row = slot.parentElement as HTMLElement;
      expect(row).toContainElement(screen.getByText(title));
      return { slotClass: slot.className, rowClass: row.className, rowTag: row.tagName };
    };

    markConversationUnread("slot-unread", 100);
    renderCard(session("slot-unread", "Review the export", { status: "idle", updated_at: 100 }));
    const unreadSlot = badgeSlot("New messages", "Review the export");
    cleanup();

    renderCard(session("slot-working", "Ship the fix", { status: "running", updated_at: 100 }));
    const workingSlot = badgeSlot("Session running", "Ship the fix");
    expect(workingSlot).toEqual(unreadSlot);
  });
});
