import { describe, expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import {
  DEFAULT_AUTOMATION_PROJECT,
  SCHEDULED_TASK_LAUNCH_LABEL_KEY,
} from "@/lib/automationSessions";
import { MUTED_LABEL_KEY } from "@/lib/sessionMute";
import { statusBucket, type StatusBucket } from "@/shell/sidebarNav";
import {
  filterKanbanCards,
  KANBAN_COLUMNS,
  kanbanColumns,
  kanbanDrop,
  kanbanPlacementKey,
  nestedAttentionLabel,
  placedKanbanColumn,
  placeKanbanCard,
  projectBoardRows,
  releasedKanbanPlacements,
  takeArrivals,
  withoutKanbanPlacements,
} from "./projectKanban";

const family = { id: "family", representative_id: "parent", pinned: false };
const row = (id: string, created_at: number, inFamily = false) =>
  ({ id, created_at, ...(inFamily ? { family } : {}) }) as Conversation;

describe("project kanban", () => {
  it("lists one card per family in its most urgent member's column, in row order", () => {
    const rows = [
      row("done_a", 1),
      row("parent", 2, true),
      row("unread", 3),
      row("nested", 4, true),
      row("done_b", 5),
    ];
    const column: Record<string, StatusBucket> = {
      done_a: "Done",
      parent: "Done",
      unread: "Unread",
      nested: "Needs attention",
      done_b: "Done",
    };
    const columns = kanbanColumns(rows, (conversation) => column[conversation.id]);

    const ids = (bucket: StatusBucket) =>
      columns.get(bucket)!.map((card) => card.members.map((member) => member.id));
    expect([...columns.keys()]).toEqual(["Draft", "Needs attention", "Working", "Unread", "Done"]);
    expect(ids("Needs attention")).toEqual([["parent", "nested"]]);
    expect(columns.get("Needs attention")![0].conversation.id).toBe("parent");
    expect(ids("Unread")).toEqual([["unread"]]);
    expect(ids("Working")).toEqual([]);
    expect(ids("Done")).toEqual([["done_a"], ["done_b"]]);
  });

  it("gives every nested session its own card in its own column with nestedCards", () => {
    const rows = [
      row("parent", 1, true),
      row("failed", 2, true),
      row("working", 3, true),
      row("lone", 4),
    ];
    const column: Record<string, StatusBucket> = {
      parent: "Done",
      failed: "Needs attention",
      working: "Working",
      lone: "Unread",
    };
    const parent = { ...rows[0], title: "Review PRs" };
    const columns = kanbanColumns([parent, ...rows.slice(1)], (c) => column[c.id], {
      nestedCards: true,
    });
    const cards = (bucket: StatusBucket) =>
      columns.get(bucket)!.map((card) => ({
        id: card.conversation.id,
        members: card.members.map((member) => member.id),
        familyHeadLabel: card.familyHeadLabel,
        attention: card.attentionMembers.length,
      }));
    expect(cards("Done")).toEqual([
      { id: "parent", members: ["parent"], familyHeadLabel: undefined, attention: 0 },
    ]);
    expect(cards("Needs attention")).toEqual([
      { id: "failed", members: ["failed"], familyHeadLabel: "Review PRs", attention: 0 },
    ]);
    expect(cards("Working")).toEqual([
      { id: "working", members: ["working"], familyHeadLabel: "Review PRs", attention: 0 },
    ]);
    expect(cards("Unread")).toEqual([
      { id: "lone", members: ["lone"], familyHeadLabel: undefined, attention: 0 },
    ]);
    expect(columns.get("Needs attention")![0].column).toBe("Needs attention");
  });

  it("names an unloaded family head from its representative title", () => {
    const unloaded = { id: "family", representative_id: "gone", pinned: false };
    const nested = (id: string, created_at: number, representative_title?: string) =>
      ({ id, created_at, family: { ...unloaded, representative_title } }) as Conversation;
    const labels = (...rows: Conversation[]) =>
      [...kanbanColumns(rows, () => "Done", { nestedCards: true }).values()]
        .flat()
        .map((card) => card.familyHeadLabel);
    expect(labels(nested("a", 1, "Automation job"), nested("b", 2, "Automation job"))).toEqual([
      "Automation job",
      "Automation job",
    ]);
    // Without a title, a nested card names no head rather than one of its siblings.
    expect(labels(nested("a", 1), nested("b", 2))).toEqual([undefined, undefined]);
    // A family without a representative is headed by its earliest loaded session.
    const leaderless = { id: "family", representative_id: null, pinned: false };
    const first = { id: "first", title: "First", created_at: 1, family: leaderless };
    const second = { id: "second", created_at: 2, family: leaderless };
    expect(labels(first as Conversation, second as Conversation)).toEqual([undefined, "First"]);
  });

  it("drops a nested failure older than the family's latest activity", () => {
    const member = (id: string, fields: Partial<Conversation>) =>
      ({
        ...row(id, 1, true),
        labels: { "omnigent.last_task_error_at": String(fields.updated_at) },
        ...fields,
      }) as Conversation;
    const columnOf = (c: Conversation): StatusBucket =>
      c.status === "failed" || (c.pending_elicitations_count ?? 0) > 0 ? "Needs attention" : "Done";
    const cardOf = (...members: Conversation[]) =>
      [...kanbanColumns(members, columnOf).values()].flat()[0];

    const parent = member("parent", { status: "idle", updated_at: 200 });
    const staleFailure = member("failed", { status: "failed", updated_at: 100 });
    const stale = cardOf(parent, staleFailure);
    expect(stale.column).toBe("Done");
    expect(stale.attentionMembers).toEqual([]);

    const freshFailure = member("failed", { status: "failed", updated_at: 300 });
    const fresh = cardOf(parent, freshFailure);
    expect(fresh.column).toBe("Needs attention");
    expect(fresh.attentionMembers).toEqual([freshFailure]);
    expect(nestedAttentionLabel(fresh)).toBe("1 failed");

    // The worker last spoke at T100, the head at T150, then recovery failed at T200.
    const silentFailure = member("failed", {
      status: "failed",
      updated_at: 100,
      labels: { "omnigent.last_task_error_at": "200" },
    });
    const beforeFailure = member("parent", { status: "idle", updated_at: 150 });
    expect(cardOf(beforeFailure, silentFailure).attentionMembers).toEqual([silentFailure]);
    const afterFailure = member("parent", { status: "idle", updated_at: 250 });
    expect(cardOf(afterFailure, silentFailure).column).toBe("Done");

    for (const timestamp of [undefined, "", "invalid", "0", "-1", "Infinity"]) {
      const unknownFailure = member("failed", {
        status: "failed",
        updated_at: 100,
        labels: timestamp === undefined ? {} : { "omnigent.last_task_error_at": timestamp },
      });
      expect(cardOf(afterFailure, unknownFailure).attentionMembers).toEqual([unknownFailure]);
    }

    // An outstanding approval rolls up however old it is.
    const asking = member("asking", {
      status: "idle",
      pending_elicitations_count: 1,
      updated_at: 1,
    });
    const approval = cardOf(parent, asking);
    expect(approval.column).toBe("Needs attention");
    expect(nestedAttentionLabel(approval)).toBe("1 needs attention");
  });

  it("counts only fresh nested failures, ties included, and approvals on failed members", () => {
    const member = (id: string, fields: Partial<Conversation>) =>
      ({
        ...row(id, 1, true),
        labels: { "omnigent.last_task_error_at": String(fields.updated_at) },
        ...fields,
      }) as Conversation;
    const columnOf = (c: Conversation): StatusBucket =>
      c.status === "failed" || (c.pending_elicitations_count ?? 0) > 0 ? "Needs attention" : "Done";
    const cardOf = (...members: Conversation[]) =>
      [...kanbanColumns(members, columnOf).values()].flat()[0];
    const parent = member("parent", { status: "idle", updated_at: 100 });

    const older = member("older", { status: "failed", updated_at: 50 });
    const newer = member("newer", { status: "failed", updated_at: 150 });
    expect(cardOf(parent, older, newer).attentionMembers.map((m) => m.id)).toEqual(["newer"]);
    const activeSibling = member("sibling", { status: "idle", updated_at: 200 });
    const superseded = cardOf(parent, newer, activeSibling);
    expect(superseded.column).toBe("Done");
    expect(superseded.attentionMembers).toEqual([]);

    const tied = member("tied", { status: "failed", updated_at: 100 });
    expect(cardOf(parent, tied).column).toBe("Needs attention");

    const askingFailed = member("asking", {
      status: "failed",
      pending_elicitations_count: 1,
      updated_at: 1,
    });
    const asking = cardOf(parent, askingFailed);
    expect(asking.column).toBe("Needs attention");
    expect(nestedAttentionLabel(asking)).toBe("1 needs attention");
  });

  it("still rolls up an older nested turn parked on a terminal prompt, and a lone head", () => {
    const columnOf = (c: Conversation) => statusBucket(c, false, false);
    const parent = { ...row("parent", 1, true), status: "idle", updated_at: 200 } as Conversation;
    const parked = {
      ...row("parked", 2, true),
      status: "running",
      blocked_on: "permission prompt",
      updated_at: 100,
    } as Conversation;
    const [card] = kanbanColumns([parent, parked], columnOf).get("Needs attention")!;
    expect(card.attentionMembers).toEqual([parked]);
    expect(nestedAttentionLabel(card)).toBe("1 needs attention");

    const lone = { ...row("parent", 1, true), status: "failed", updated_at: 1 } as Conversation;
    const [head] = kanbanColumns([lone], columnOf).get("Needs attention")!;
    expect(head.members).toEqual([lone]);
    expect(nestedAttentionLabel(head)).toBeNull();
  });

  it("keeps a failed head in Needs attention without a nested note", () => {
    const failedHead = {
      ...row("parent", 1, true),
      status: "failed",
      updated_at: 100,
    } as Conversation;
    const newer = { ...row("nested", 2, true), status: "idle", updated_at: 200 } as Conversation;
    const columnOf = (c: Conversation): StatusBucket =>
      c.status === "failed" ? "Needs attention" : "Done";
    const [card] = kanbanColumns([failedHead, newer], columnOf).get("Needs attention")!;
    expect(card.conversation.id).toBe("parent");
    expect(nestedAttentionLabel(card)).toBeNull();
  });

  it("accepts a card on any other lane, marking it read on Done and unread on Unread", () => {
    const card = (column: StatusBucket) => ({
      conversation: row("a", 1),
      members: [],
      column,
      attentionMembers: [],
    });
    expect(kanbanDrop(card("Unread"), "Done")).toEqual({ readChange: "mark_read" });
    expect(kanbanDrop(card("Needs attention"), "Done")).toEqual({ readChange: "mark_read" });
    expect(kanbanDrop(card("Done"), "Unread")).toEqual({ readChange: "mark_unread" });
    expect(kanbanDrop(card("Unread"), "Working")).toEqual({ readChange: null });
    expect(kanbanDrop(card("Done"), "Draft")).toEqual({ readChange: null });
    expect(kanbanDrop(card("Working"), "Needs attention")).toEqual({ readChange: null });
    for (const column of KANBAN_COLUMNS) expect(kanbanDrop(card(column), column)).toBeNull();
  });

  it("never drops a muted session into Unread", () => {
    const muted = { ...row("a", 1), labels: { [MUTED_LABEL_KEY]: "1" } } as Conversation;
    const card = (column: StatusBucket) => ({
      conversation: muted,
      members: [muted],
      column,
      attentionMembers: [],
    });
    expect(kanbanDrop(card("Done"), "Unread")).toBeNull();
    expect(kanbanDrop(card("Needs attention"), "Unread")).toBeNull();
    // Clearing unread output stays available.
    expect(kanbanDrop(card("Unread"), "Done")).toEqual({ readChange: "mark_read" });
  });

  describe("placements", () => {
    const failed = (overrides: Partial<Conversation> = {}) =>
      ({
        ...row("failed", 1),
        status: "failed",
        updated_at: 10,
        labels: { "omnigent.last_task_error_at": "10" },
        ...overrides,
      }) as Conversation;
    const liveColumnOf = (c: Conversation) => statusBucket(c, false, false);
    const cardOf = (...members: Conversation[]) => ({
      conversation: members[0],
      members,
      column: liveColumnOf(members[0]),
      attentionMembers: [],
    });

    it("holds a failed session in Done until its state changes", () => {
      const session = failed();
      const placements = placeKanbanCard({}, cardOf(session), "Done", liveColumnOf, 5);
      expect(placements).toEqual({
        failed: { lane: "Done", key: kanbanPlacementKey(session), placedAt: 5 },
      });
      expect(placedKanbanColumn(session, "Needs attention", placements)).toBe("Done");
      // Each change to what decides the live lane releases the placement.
      const changes: Partial<Conversation>[] = [
        { status: "running" },
        { updated_at: 11 },
        { pending_elicitations_count: 1 },
        { blocked_on: "terminal" },
        { background_work_running: true },
        { labels: { "omnigent.last_task_error_at": "12" } },
      ];
      for (const change of changes) {
        expect(placedKanbanColumn(failed(change), "Needs attention", placements)).toBe(
          "Needs attention",
        );
      }
    });

    it("releases a placement once its session is seen in another state", () => {
      const session = failed();
      const placements = placeKanbanCard({}, cardOf(session), "Done", liveColumnOf, 5);
      expect(releasedKanbanPlacements([session, row("other", 1)], placements)).toEqual([]);
      expect(releasedKanbanPlacements([failed({ status: "running" })], placements)).toEqual([
        "failed",
      ]);
    });

    it("removes only the released placements", () => {
      const placements = placeKanbanCard(
        {},
        cardOf(failed(), failed({ id: "other" })),
        "Done",
        liveColumnOf,
        5,
      );
      expect(Object.keys(withoutKanbanPlacements(placements, ["failed"]))).toEqual(["other"]);
      expect(placements).toHaveProperty("failed");
    });

    it("keeps a running session's placement while its activity advances", () => {
      const running = { ...row("run", 1), status: "running", updated_at: 10 } as Conversation;
      const placements = placeKanbanCard({}, cardOf(running), "Done", liveColumnOf, 5);
      expect(placedKanbanColumn({ ...running, updated_at: 20 }, "Working", placements)).toBe(
        "Done",
      );
      expect(
        placedKanbanColumn({ ...running, status: "idle", updated_at: 20 }, "Unread", placements),
      ).toBe("Unread");
    });

    it("drops the placement of a card moved back to its live lane", () => {
      const session = failed();
      const placed = placeKanbanCard({}, cardOf(session), "Done", liveColumnOf, 5);
      const back = placeKanbanCard(placed, cardOf(session), "Needs attention", liveColumnOf, 6);
      expect(back).toEqual({});
    });

    it("places every member of a family card, so the whole card moves", () => {
      const head = { ...row("parent", 1, true), status: "idle", updated_at: 10 } as Conversation;
      const nested = { ...failed(), id: "nested", family } as Conversation;
      const card = cardOf(head, nested);
      const placements = placeKanbanCard({}, card, "Draft", liveColumnOf, 5);
      const [moved] = kanbanColumns([head, nested], (c) =>
        placedKanbanColumn(c, liveColumnOf(c), placements),
      ).get("Draft")!;
      expect(moved.members.map((member) => member.id)).toEqual(["parent", "nested"]);
      // A member already in the target lane needs no placement.
      expect(Object.keys(placeKanbanCard({}, card, "Done", liveColumnOf, 5))).toEqual(["nested"]);
    });

    it("never shows a muted session in Unread", () => {
      const session = { ...failed(), labels: {} } as Conversation;
      const placements = {
        failed: { lane: "Unread" as const, key: kanbanPlacementKey(session), placedAt: 5 },
      };
      const muted = { ...session, labels: { [MUTED_LABEL_KEY]: "1" } } as Conversation;
      expect(placedKanbanColumn(session, "Needs attention", placements)).toBe("Unread");
      expect(placedKanbanColumn(muted, "Needs attention", placements)).toBe("Needs attention");
    });
  });

  it("keeps cards with any session matching the search, ignoring case and padding", () => {
    const titled = (id: string, title: string) => ({ id, title }) as Conversation;
    const card = (...members: Conversation[]) => ({
      conversation: members[0],
      members,
      column: "Done" as const,
      attentionMembers: [],
    });
    const lone = card(titled("a", "Fix login bug"));
    const withNested = card(titled("b", "Refactor"), titled("c", "Add LOGIN test"));
    const unrelated = card(titled("d", "Update docs"));
    const cards = [lone, withNested, unrelated];

    expect(filterKanbanCards(cards, "  login ")).toEqual([lone, withNested]);
    expect(filterKanbanCards(cards, "missing")).toEqual([]);
    expect(filterKanbanCards(cards, " ")).toEqual(cards);
  });

  it("adds runs shared with the viewer to the default automation board only", () => {
    const session = (id: string, fields: Partial<Conversation>) =>
      ({ id, created_at: 1, owner: "viewer", ...fields }) as Conversation;
    const own = session("own", { project_id: "automation" });
    const ownArchived = session("own_archived", { project_id: "automation", archived: true });
    const sharedRun = session("shared_run", {
      owner: "teammate",
      labels: { [SCHEDULED_TASK_LAUNCH_LABEL_KEY]: "task" },
    });
    const sharedChat = session("shared_chat", { owner: "teammate" });
    const automation = { id: "automation", name: DEFAULT_AUTOMATION_PROJECT };
    const ids = (rows: Conversation[]) => rows.map((conversation) => conversation.id);

    expect(
      ids(projectBoardRows([own, ownArchived], [own, sharedRun, sharedChat], automation, "viewer")),
    ).toEqual(["own", "shared_run"]);
    expect(
      ids(projectBoardRows([], [sharedRun], { id: "other", name: "Other project" }, "viewer")),
    ).toEqual([]);
  });

  it("reports only newly created rows as arrivals, once each", () => {
    const known = new Set(["seen"]);
    const rows = [row("seen", 990), row("new", 990), row("paged_in", 100)];
    expect(takeArrivals(rows, known, 1000)).toEqual(["new"]);
    expect(known).toEqual(new Set(["seen", "new", "paged_in"]));
    expect(takeArrivals(rows, known, 1000)).toEqual([]);
  });
});
