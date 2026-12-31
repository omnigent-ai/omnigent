import { describe, expect, it } from "vitest";

import {
  applyMissing,
  applyNotModified,
  applyRead,
  applyWrite,
  emptyEntry,
  mergeEntries,
  type ReadAnswer,
} from "./merge";
import type { CatalogEntry, GroupValidators } from "./types";

const URL = "https://github.com/example-org/example-repo/pull/7";
const READER = {
  sessionId: "conv_1",
  hostId: "host-1",
  githubHost: "github.com",
  login: "active-user",
};
const HEAD = "a".repeat(40);
const PULL_ETAG: GroupValidators = { group: "pull", etag: 'W/"pull-1"', readAt: 100 };

function entry(): CatalogEntry {
  return emptyEntry(
    { pr: URL, reader: READER },
    { url: URL, repository: "example-org/example-repo", number: 7 },
    1,
  );
}

/** A pull group's 200: every field it brings, with its ETag. */
function pullAnswer(
  readAt: number,
  title: string,
  etag: GroupValidators | null = PULL_ETAG,
): ReadAnswer {
  return {
    readAt,
    data: {
      title,
      state: "OPEN",
      isDraft: false,
      author: "author-user",
      requestedReviewers: [{ login: "reviewer-user", kind: "user" }],
      labels: [{ name: "bug", color: "d73a4a" }],
      additions: 1,
      deletions: 2,
      changedFiles: 3,
      updatedAt: 1_700_000_000_000,
      headSha: HEAD,
      baseSha: "b".repeat(40),
    },
    fields: ["title", "state", "author", "reviewers", "labels", "size", "updatedAt", "refs"],
    validators: etag ? [{ ...etag, readAt }] : [],
  };
}

describe("applyRead", () => {
  it("replaces a field only with a newer read_at", () => {
    const item = entry();
    applyRead(item, { readAt: 20, data: { title: "Newer" }, fields: ["title"] });

    expect(applyRead(item, { readAt: 10, data: { title: "Older" }, fields: ["title"] })).toBe(
      false,
    );
    expect(applyRead(item, { readAt: 20, data: { title: "Same time" }, fields: ["title"] })).toBe(
      false,
    );
    expect(item.data.title).toBe("Newer");
    expect(applyRead(item, { readAt: 30, data: { title: "Latest" }, fields: ["title"] })).toBe(
      true,
    );
    expect(item.data.title).toBe("Latest");
  });

  it("covers only its own fields: a title-only answer never blanks reviewers", () => {
    const item = entry();
    applyRead(item, pullAnswer(10, "First"));

    applyRead(item, { readAt: 20, data: { title: "Second" }, fields: ["title"] });

    expect(item.data.requestedReviewers).toEqual([{ login: "reviewer-user", kind: "user" }]);
    expect(item.data.title).toBe("Second");
  });

  it("replaces MERGED only with a refresh's answer", () => {
    const item = entry();
    applyRead(item, { readAt: 10, data: { state: "MERGED", isDraft: false }, fields: ["state"] });

    applyRead(item, { readAt: 20, data: { state: "OPEN", isDraft: false }, fields: ["state"] });
    expect(item.data.state).toBe("MERGED");

    applyRead(item, {
      readAt: 30,
      data: { state: "CLOSED", isDraft: false },
      fields: ["state"],
      refresh: true,
    });
    expect(item.data.state).toBe("CLOSED");
  });
});

describe("a 304", () => {
  it("confirms the values its own ETag's 200 brought, raising their stamps", () => {
    const item = entry();
    applyRead(item, pullAnswer(10, "From the 200"));

    expect(applyNotModified(item, { ...PULL_ETAG, readAt: 10 }, 50)).toBe(true);

    expect(item.data.title).toBe("From the 200");
    expect(item.setAt.title).toEqual({ readAt: 50, source: "read" });
    expect(item.confirmedAt.pull).toBe(50);
  });

  it("confirms nothing once another read updated one of the group's fields", () => {
    const item = entry();
    applyRead(item, pullAnswer(10, "From the 200"));
    // A cold fill's title is newer than the ETag's 200: the group no longer matches its ETag.
    applyRead(item, { readAt: 20, data: { title: "From the cold fill" }, fields: ["title"] });

    expect(item.validators.pull).toBeUndefined();
    expect(applyNotModified(item, { ...PULL_ETAG, readAt: 10 }, 50)).toBe(false);
    expect(item.setAt.labels).toEqual({ readAt: 10, source: "read" });
    expect(item.confirmedAt.pull).toBe(10);
  });

  it("confirms nothing for an ETag it doesn't hold", () => {
    const item = entry();
    applyRead(item, pullAnswer(10, "From the 200"));

    expect(applyNotModified(item, { group: "pull", etag: 'W/"other"', readAt: 10 }, 50)).toBe(
      false,
    );
    expect(item.setAt.title?.readAt).toBe(10);
  });

  it("keeps a group's ETag only when its 200 brought every field of the group", () => {
    const item = entry();
    applyRead(item, {
      readAt: 10,
      data: { title: "Only the title" },
      fields: ["title"],
      validators: [PULL_ETAG],
    });

    expect(item.validators.pull).toBeUndefined();
  });
});

describe("a write", () => {
  it("holds its field until a read with a later read_at", () => {
    const item = entry();
    applyRead(item, pullAnswer(10, "Before"));

    applyWrite(item, { labels: [{ name: "shipped", color: null }] }, 30);
    // A probe GitHub answered before the change arrives late: it can't revert the write.
    applyRead(item, pullAnswer(20, "Before"));

    expect(item.data.labels).toEqual([{ name: "shipped", color: null }]);
    expect(item.setAt.labels).toEqual({ readAt: 30, source: "write" });
    applyRead(item, pullAnswer(40, "After"));
    expect(item.data.labels).toEqual([{ name: "bug", color: "d73a4a" }]);
  });

  it("drops the pull's ETag when it touches its fields, so no 304 confirms the state before it", () => {
    const item = entry();
    applyRead(item, pullAnswer(10, "Before"));

    applyWrite(item, { requestedReviewers: [] }, 30);

    expect(item.validators.pull).toBeUndefined();
    expect(applyNotModified(item, { ...PULL_ETAG, readAt: 10 }, 50)).toBe(false);
  });
});

describe("missing", () => {
  it("drops the entry's data, and only a newer read undoes it", () => {
    const item = entry();
    applyRead(item, pullAnswer(10, "Here"));

    expect(applyMissing(item, 20)).toBe(true);
    expect(item.status).toBe("missing");
    expect(item.data).toEqual({ url: URL, repository: "example-org/example-repo", number: 7 });
    expect(item.validators).toEqual({});
    expect(applyRead(item, pullAnswer(15, "Late"))).toBe(false);
    expect(applyRead(item, pullAnswer(25, "Back"))).toBe(true);
    expect(item.status).toBe("found");
  });
});

describe("mergeEntries", () => {
  it("takes each field from the side that set it later", () => {
    const stored = entry();
    const mine = entry();
    applyRead(stored, { readAt: 30, data: { title: "Stored, newer" }, fields: ["title"] });
    applyRead(mine, { readAt: 20, data: { title: "Mine, older" }, fields: ["title"] });
    applyRead(mine, { readAt: 25, data: { author: "author-user" }, fields: ["author"] });

    const merged = mergeEntries(stored, mine);

    expect(merged.data.title).toBe("Stored, newer");
    expect(merged.data.author).toBe("author-user");
  });

  it("keeps a group's ETag only from a side whose values for the whole group were kept", () => {
    const stored = entry();
    const mine = entry();
    applyRead(mine, pullAnswer(10, "Mine"));
    // The other tab read a newer title from a cold fill: the pull group is now mixed.
    applyRead(stored, { readAt: 20, data: { title: "Theirs" }, fields: ["title"] });

    const merged = mergeEntries(stored, mine);

    expect(merged.data.title).toBe("Theirs");
    expect(merged.data.labels).toEqual([{ name: "bug", color: "d73a4a" }]);
    expect(merged.validators.pull).toBeUndefined();
    expect(mergeEntries(entry(), mine).validators.pull).toEqual({ ...PULL_ETAG, readAt: 10 });
  });

  it("keeps the review decision only with the reviews it was read with", () => {
    const decided = entry();
    const undecided = entry();
    const reviews = { reviews: [{ login: "approver-user", state: "APPROVED" as const }] };
    const decision = { decision: "REVIEW_REQUIRED" as const, headSha: HEAD };
    applyRead(decided, {
      readAt: 10,
      data: reviews,
      fields: ["reviews"],
      reviewDecision: decision,
    });
    // An older tab's newer reviews carry no decision.
    applyRead(undecided, { readAt: 20, data: reviews, fields: ["reviews"] });

    expect(mergeEntries(undecided, decided).reviewDecision).toBeUndefined();
    expect(mergeEntries(entry(), decided).reviewDecision).toEqual(decision);
    applyMissing(decided, 30);
    expect(decided.reviewDecision).toBeUndefined();
  });
});
