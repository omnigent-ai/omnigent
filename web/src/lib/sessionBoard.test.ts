import { describe, expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import {
  BOARD_ACCEPTED_LABEL_KEY,
  boardAcceptedRevision,
  boardColumn,
  canAcceptOnBoard,
  groupBoardColumns,
  isBoardAccepted,
} from "./sessionBoard";

function row(overrides: Partial<Conversation> = {}): Conversation {
  return {
    id: "conv_a",
    object: "conversation",
    title: "A",
    created_at: 1_700_000_000,
    updated_at: 1_700_000_100,
    labels: {},
    permission_level: null,
    status: "idle",
    board_revision: "rev_current",
    ...overrides,
  };
}

const accepted = (revision = "rev_current") => ({
  [BOARD_ACCEPTED_LABEL_KEY]: `${revision}:3f9a0c1d2e4b`,
});

describe("boardAcceptedRevision", () => {
  it("reads the accepted revision and ignores reopened or unchecked values", () => {
    expect(boardAcceptedRevision(row({ labels: accepted("rev_a") }))).toBe("rev_a");
    expect(boardAcceptedRevision(row({ labels: { [BOARD_ACCEPTED_LABEL_KEY]: "" } }))).toBeNull();
    expect(
      boardAcceptedRevision(row({ labels: { [BOARD_ACCEPTED_LABEL_KEY]: ":3f9a0c1d2e4b" } })),
    ).toBeNull();
    // A server without Board review stores the sent revision as-is, unchecked.
    expect(
      boardAcceptedRevision(row({ labels: { [BOARD_ACCEPTED_LABEL_KEY]: "rev_current" } })),
    ).toBeNull();
    expect(boardAcceptedRevision(row())).toBeNull();
  });
});

describe("isBoardAccepted", () => {
  it("holds only while the session is at the accepted revision", () => {
    expect(isBoardAccepted(row({ labels: accepted() }))).toBe(true);
    expect(isBoardAccepted(row({ labels: accepted("rev_older") }))).toBe(false);
    // A server without revisions can't show the accepted state is still current.
    expect(isBoardAccepted(row({ labels: accepted(), board_revision: undefined }))).toBe(false);
  });

  it("reopens on same-second activity from a writer that left the label alone", () => {
    // The writer kept updated_at but advanced the revision.
    const reviewed = row({ labels: accepted("rev_reviewed"), board_revision: "rev_reviewed" });
    expect(isBoardAccepted(reviewed)).toBe(true);
    expect(isBoardAccepted({ ...reviewed, board_revision: "rev_after_output" })).toBe(false);
  });
});

describe("boardColumn", () => {
  it("puts pending approvals and terminal prompts in Needs you, even when accepted", () => {
    const labels = accepted();
    expect(boardColumn(row({ status: "running", pending_elicitations_count: 1, labels }))).toBe(
      "needs_you",
    );
    expect(boardColumn(row({ status: "running", blocked_on: "permission prompt" }))).toBe(
      "needs_you",
    );
  });

  it("puts running turns and background work in Running", () => {
    expect(boardColumn(row({ status: "running" }))).toBe("running");
    expect(boardColumn(row({ status: "idle", background_work_running: true }))).toBe("running");
  });

  it("keeps idle work in Needs review until it is accepted", () => {
    expect(boardColumn(row())).toBe("needs_review");
    expect(boardColumn(row({ labels: accepted() }))).toBe("done");
    // New activity after acceptance reopens the review.
    expect(boardColumn(row({ labels: accepted("rev_older") }))).toBe("needs_review");
  });

  it("asks for attention on a failed turn until the user accepts it", () => {
    expect(boardColumn(row({ status: "failed" }))).toBe("needs_you");
    // An idle row whose latest activity the server recorded as an error, as the sidebar reads it.
    const errored = { "omnigent.latest_activity_error": "error" };
    expect(boardColumn(row({ status: "idle", labels: errored }))).toBe("needs_you");
    expect(canAcceptOnBoard(row({ status: "idle", labels: errored }))).toBe(true);
    expect(boardColumn(row({ status: "idle", labels: { ...errored, ...accepted() } }))).toBe(
      "done",
    );
    expect(boardColumn(row({ status: "failed", labels: accepted() }))).toBe("done");
  });

  it("keeps a failure with background work still running out of Done", () => {
    const errored = { "omnigent.latest_activity_error": "error" };
    for (const failure of [
      { status: "failed" as const, labels: {} },
      { status: "idle" as const, labels: errored },
    ]) {
      const working = row({ ...failure, background_work_running: true });
      expect(boardColumn(working)).toBe("needs_you");
      expect(canAcceptOnBoard(working)).toBe(false);
      const acceptedWhileWorking = row({
        ...failure,
        background_work_running: true,
        labels: { ...failure.labels, ...accepted() },
      });
      expect(boardColumn(acceptedWhileWorking)).toBe("needs_you");
      expect(canAcceptOnBoard(acceptedWhileWorking)).toBe(false);
    }
  });
});

describe("disconnected hosts", () => {
  it("needs the user, without an Accept, until the host is back", () => {
    const disconnected = { "omnigent.latest_activity_error": "disconnected" };
    const row_ = row({ labels: disconnected, host_online: false });
    expect(boardColumn(row_)).toBe("needs_you");
    expect(canAcceptOnBoard(row_)).toBe(false);
    expect(boardColumn(row({ labels: disconnected, host_online: true }))).toBe("needs_review");
  });
});

describe("canAcceptOnBoard", () => {
  it("offers Accept only for idle work that is not already accepted", () => {
    expect(canAcceptOnBoard(row())).toBe(true);
    expect(canAcceptOnBoard(row({ status: "failed" }))).toBe(true);
    expect(canAcceptOnBoard(row({ status: "running" }))).toBe(false);
    expect(canAcceptOnBoard(row({ pending_elicitations_count: 2 }))).toBe(false);
    expect(canAcceptOnBoard(row({ labels: accepted() }))).toBe(false);
  });
});

describe("groupBoardColumns", () => {
  it("orders each column by latest activity and drops archived and provisional rows", () => {
    const columns = groupBoardColumns([
      row({ id: "old_review", updated_at: 10 }),
      row({ id: "new_review", updated_at: 30 }),
      row({ id: "running", status: "running", updated_at: 20 }),
      row({ id: "archived", archived: true, updated_at: 40 }),
      row({ id: "temp:new", provisional: true, updated_at: 50 }),
    ]);
    expect(columns.needs_review.map((c) => c.id)).toEqual(["new_review", "old_review"]);
    expect(columns.running.map((c) => c.id)).toEqual(["running"]);
    expect(columns.needs_you).toEqual([]);
    expect(columns.done).toEqual([]);
  });
});
