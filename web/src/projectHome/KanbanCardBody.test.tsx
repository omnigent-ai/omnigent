import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { Conversation } from "@/hooks/useConversations";
import { isConversationUnseen, markConversationUnread } from "@/hooks/useUnseenConversations";
import { fetchPreviousAssistantMessage } from "@/lib/lastAssistantText";
import type * as LastAssistantText from "@/lib/lastAssistantText";
import { statusBucket } from "@/shell/sidebarNav";
import { KanbanCardBody } from "./ProjectKanbanBoard";
import { kanbanColumns, type KanbanCard } from "./projectKanban";

vi.mock("@/lib/lastAssistantText", async (importOriginal) => ({
  ...(await importOriginal<typeof LastAssistantText>()),
  fetchPreviousAssistantMessage: vi.fn(async () => null),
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
// The board's own classifier: the Unread lane comes from the browser's unread
// marks, so a fixture must be marked unread to land there.
const columnOf = (c: Conversation) =>
  statusBucket(c, isConversationUnseen(c.id, c.updated_at, c.status), false);

const cardOf = (...members: Conversation[]): KanbanCard =>
  [...kanbanColumns(members, columnOf).values()].flat()[0];

function cardBody(card: KanbanCard, hideAwaitingTag: boolean, queryClient: QueryClient) {
  return (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <KanbanCardBody card={card} hideAwaitingTag={hideAwaitingTag} />
      </TooltipProvider>
    </QueryClientProvider>
  );
}

function renderCardBody(
  card: KanbanCard,
  hideAwaitingTag = false,
  queryClient = new QueryClient(),
) {
  const view = render(cardBody(card, hideAwaitingTag, queryClient));
  return {
    rerender: (nextCard: KanbanCard) =>
      view.rerender(cardBody(nextCard, hideAwaitingTag, queryClient)),
  };
}

/** The preview query's cache entry, to await its settlement instead of sleeping. */
function previewQueryState(queryClient: QueryClient, updatedAt: number, running: boolean) {
  return queryClient.getQueryState(["kanban-last-response", "head", updatedAt, running]);
}

function renderCard(...members: Conversation[]) {
  const card = cardOf(...members);
  renderCardBody(card);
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

  it("names the family on a nested session's own card, without a nested count", () => {
    const head = session("head", "Review PRs", { status: "idle", updated_at: 100 });
    const failed = session("nested", "Review PR 42", { status: "failed", updated_at: 200 });
    const columns = kanbanColumns([head, failed], columnOf, { nestedCards: true });
    const [nestedCard] = columns.get("Needs attention")!;
    renderCardBody(nestedCard);
    expect(screen.getByText("Review PR 42")).toBeVisible();
    expect(screen.getByTestId("kanban-card-family-head")).toHaveTextContent("Nested in Review PRs");
    expect(screen.queryByTestId("kanban-card-nested")).toBeNull();
    expect(screen.queryByTestId("kanban-card-nested-attention")).toBeNull();
    cleanup();

    renderCardBody(columns.get("Done")![0]);
    expect(screen.getByText("Review PRs")).toBeVisible();
    expect(screen.queryByTestId("kanban-card-family-head")).toBeNull();
    expect(screen.queryByTestId("kanban-card-nested")).toBeNull();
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

  const laneCases = [
    {
      column: "Working",
      session: { id: "lane-working", status: "running", updated_at: 100 },
      badge: "Session running",
      badgeVisible: true,
      markUnread: false,
    },
    {
      column: "Needs attention",
      session: {
        id: "lane-awaiting",
        status: "running",
        updated_at: 100,
        pending_elicitations_count: 1,
      },
      badge: "1 approval prompt waiting",
      // The lane title already says it, so the board hides the awaiting tag.
      badgeVisible: false,
      markUnread: false,
    },
    {
      column: "Needs attention",
      session: { id: "lane-failed", status: "failed", updated_at: 100 },
      badge: "Latest message is an error",
      badgeVisible: true,
      markUnread: false,
    },
    {
      column: "Unread",
      session: { id: "lane-unread", status: "idle", updated_at: 100 },
      badge: "New messages",
      badgeVisible: true,
      markUnread: true,
    },
    {
      column: "Done",
      session: { id: "lane-done", status: "idle", updated_at: 100 },
      badge: null,
      badgeVisible: false,
      markUnread: false,
    },
  ] as const;

  it.each(laneCases)(
    "shows the last response on $column cards and asks the session for it",
    async ({ column, session: cardSession, badge, badgeVisible, markUnread }) => {
      if (markUnread) markConversationUnread(cardSession.id, cardSession.updated_at);
      vi.mocked(fetchPreviousAssistantMessage).mockResolvedValue("Found the stale status check.");
      const card = cardOf(session(cardSession.id, "Triage the report", cardSession));
      expect(card.column).toBe(column);
      renderCardBody(card, column === "Needs attention");
      expect(await screen.findByTestId("kanban-card-response")).toHaveTextContent(
        "Found the stale status check.",
      );
      expect(fetchPreviousAssistantMessage).toHaveBeenCalledWith(cardSession.id);
      if (badge === null) {
        expect(screen.queryByTestId("session-state-badge")).toBeNull();
      } else if (badgeVisible) {
        expect(screen.getByRole("img", { name: badge })).toBeVisible();
      } else {
        expect(screen.queryByRole("img", { name: badge })).toBeNull();
      }
    },
  );

  it("renders the unread and working dots in the same header slot", async () => {
    vi.mocked(fetchPreviousAssistantMessage).mockResolvedValue("Found the stale status check.");
    const badgeSlot = (badgeLabel: string, title: string) => {
      const dot = screen.getByRole("img", { name: badgeLabel });
      const slot = dot.parentElement as HTMLElement;
      const row = slot.parentElement as HTMLElement;
      expect(row).toContainElement(screen.getByText(title));
      return { slotClass: slot.className, rowClass: row.className, rowTag: row.tagName };
    };

    markConversationUnread("slot-unread", 100);
    renderCardBody(
      cardOf(session("slot-unread", "Review the export", { status: "idle", updated_at: 100 })),
    );
    const unreadSlot = badgeSlot("New messages", "Review the export");
    cleanup();

    renderCardBody(
      cardOf(session("slot-working", "Ship the fix", { status: "running", updated_at: 100 })),
    );
    const workingSlot = badgeSlot("Session running", "Ship the fix");
    expect(workingSlot).toEqual(unreadSlot);
    // The body-level working indicator is gone; only the header dot remains.
    expect(screen.queryByRole("status", { name: "Working" })).toBeNull();
    expect(await screen.findByTestId("kanban-card-response")).toBeVisible();
  });

  it("keeps the shown response when a newer fetch comes back without one", async () => {
    vi.mocked(fetchPreviousAssistantMessage)
      .mockResolvedValueOnce("First reply. Second sentence.")
      .mockResolvedValueOnce(undefined);
    const queryClient = new QueryClient();
    const view = renderCardBody(
      cardOf(session("head", "Ship the fix", { status: "running", updated_at: 100 })),
      false,
      queryClient,
    );
    expect(await screen.findByTestId("kanban-card-response")).toHaveTextContent("First reply.");
    // Mid-turn activity bumps updated_at and the refetch finds no newer reply;
    // the card must keep the response it was already showing.
    view.rerender(cardOf(session("head", "Ship the fix", { status: "running", updated_at: 200 })));
    await waitFor(() => expect(previewQueryState(queryClient, 200, true)?.status).toBe("success"));
    expect(screen.getByTestId("kanban-card-response")).toHaveTextContent("First reply.");
  });

  it("fetches the finished turn's reply when a running session completes in the same second", async () => {
    vi.mocked(fetchPreviousAssistantMessage)
      .mockResolvedValueOnce("Turn still going. Answer A.")
      .mockResolvedValueOnce("Turn finished with answer B.");
    const queryClient = new QueryClient();
    const view = renderCardBody(
      cardOf(session("head", "Ship the fix", { status: "running", updated_at: 100 })),
      false,
      queryClient,
    );
    expect(await screen.findByTestId("kanban-card-response")).toHaveTextContent(
      "Turn still going. Answer A.",
    );
    // Completion can leave updated_at on the same whole second, so the
    // running→idle transition alone must refresh the preview.
    view.rerender(cardOf(session("head", "Ship the fix", { status: "idle", updated_at: 100 })));
    await waitFor(() => expect(previewQueryState(queryClient, 100, false)?.status).toBe("success"));
    expect(await screen.findByTestId("kanban-card-response")).toHaveTextContent(
      "Turn finished with answer B.",
    );
  });

  it("never shows a late stale reply from a superseded fetch", async () => {
    // Deferred promises, so the two overlapping fetches can resolve out of order.
    let resolveOlder: (text: string | undefined) => void = () => {};
    let resolveNewer: (text: string | undefined) => void = () => {};
    vi.mocked(fetchPreviousAssistantMessage)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveOlder = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveNewer = resolve;
          }),
      )
      .mockResolvedValueOnce(undefined);
    const queryClient = new QueryClient();
    const view = renderCardBody(
      cardOf(session("head", "Ship the fix", { status: "running", updated_at: 100 })),
      false,
      queryClient,
    );
    // The newer key's fetch wins the race and its reply is shown.
    view.rerender(cardOf(session("head", "Ship the fix", { status: "running", updated_at: 200 })));
    resolveNewer("Newer reply B.");
    expect(await screen.findByTestId("kanban-card-response")).toHaveTextContent("Newer reply B.");
    // The older key's fetch lands late, after the card moved on; wait until its
    // result is in the cache before starting the next key.
    resolveOlder("Older reply A.");
    await waitFor(() => expect(previewQueryState(queryClient, 100, true)?.status).toBe("success"));
    // A later refetch comes back empty; the shown reply must not regress to A.
    view.rerender(cardOf(session("head", "Ship the fix", { status: "idle", updated_at: 300 })));
    await waitFor(() => expect(previewQueryState(queryClient, 300, false)?.status).toBe("success"));
    // Flush the query's scheduled notification so the DOM reflects the settled
    // result before judging the outcome.
    await act(async () => {});
    expect(screen.getByTestId("kanban-card-response")).toHaveTextContent("Newer reply B.");
    expect(screen.getByTestId("kanban-card-response")).not.toHaveTextContent("Older reply A.");
  });
});
