import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

import {
  createSessionReferenceLookups,
  FAILED_RETRY_MS,
  followSharedReferenceAnswers,
  MAX_ATTEMPTS_PER_REFERENCE,
  seedSessionReferences,
  type KnownSessionPullRequests,
  type SessionPullRequestSeed,
  sessionPullRequestSeeds,
  type SessionReferenceLookups,
} from "./sessionLookups";
import {
  FOUND_FRESH_MS,
  type ReferenceLookup,
  referenceQueryKey,
} from "./useReferencedPullRequest";

const FOUND: ReferenceLookup = {
  kind: "found",
  pr: {
    url: "u",
    number: 1,
    title: "t",
    state: "OPEN",
    is_draft: false,
    repository: "acme/app",
    updated_at: null,
  },
  readAt: 1_000,
};

/** Sends `key`'s lookup the way the view does: only where the record doesn't answer it. */
function lookUp(
  { budget, record }: SessionReferenceLookups,
  key: string,
  url: string,
  now: number,
  answer: ReferenceLookup,
): "sent" | "answered by the record" | "over the cap" {
  if (!budget.admit(key, url)) return "over the cap";
  if (record.insteadOfLookup(key, now)) return "answered by the record";
  record.sent(key);
  record.answered(key, answer);
  return "sent";
}

describe("createSessionReferenceLookups", () => {
  it("sends each reference once, and answers every later read from what came back", () => {
    const lookups = createSessionReferenceLookups();
    expect(lookUp(lookups, "a", "https://x/1", 0, FOUND)).toBe("sent");
    // However stale it's become, or wherever the cache let it go.
    expect(lookUp(lookups, "a", "https://x/1", 60 * 60_000, FOUND)).toBe("answered by the record");
    expect(lookups.record.remembered("a")).toEqual(FOUND);
    const missing: ReferenceLookup = { kind: "missing", readAt: 0 };
    expect(lookUp(lookups, "b", "https://x/2", 0, missing)).toBe("sent");
    expect(lookups.record.insteadOfLookup("b", 60 * 60_000)).toEqual(missing);
  });

  it("retries a failure once, and only once it has waited", () => {
    const lookups = createSessionReferenceLookups();
    const failed: ReferenceLookup = { kind: "failed", readAt: 1_000 };
    expect(lookUp(lookups, "a", "https://x/1", 1_000, failed)).toBe("sent");
    expect(lookUp(lookups, "a", "https://x/1", 1_000 + FAILED_RETRY_MS - 1, failed)).toBe(
      "answered by the record",
    );
    const again: ReferenceLookup = { kind: "failed", readAt: 1_000 + FAILED_RETRY_MS };
    expect(lookUp(lookups, "a", "https://x/1", again.readAt, again)).toBe("sent");
    expect(lookUp(lookups, "a", "https://x/1", again.readAt + 10 * FAILED_RETRY_MS, again)).toBe(
      "answered by the record",
    );
  });

  it("keeps the newest answer, whoever read it, and a failure never replaces one", () => {
    const { record } = createSessionReferenceLookups();
    const newer: ReferenceLookup = { ...FOUND, readAt: FOUND.readAt + 1 };
    record.answered("a", newer);
    record.answered("a", FOUND);
    record.answered("a", { kind: "failed", readAt: FOUND.readAt + 2 });
    expect(record.remembered("a")).toEqual(newer);
    // What another read said stands in for this view's own, so it never sends one.
    expect(record.insteadOfLookup("a", 0)).toEqual(newer);
  });

  it("follows a PR it only watches, and still sends its own lookup while it has no answer", () => {
    const { record } = createSessionReferenceLookups();
    expect(record.tracks("a")).toBe(false);
    record.watch("a");
    expect(record.tracks("a")).toBe(true);
    expect(record.insteadOfLookup("a", 0)).toBeUndefined();
    record.answered("a", FOUND);
    record.watch("a");
    expect(record.insteadOfLookup("a", 0)).toEqual(FOUND);
  });

  it("counts nothing for a lookup held before it went out", () => {
    const { budget, record } = createSessionReferenceLookups();
    expect(budget.admit("a", "https://x/1")).toBe(true);
    // Held in the queue: never sent, so it may still go out later.
    expect(record.insteadOfLookup("a", 0)).toBeUndefined();
    expect(record.remembered("a")).toBeUndefined();
  });

  it("caps a view at 60 PRs, reading one again as another account without more of the cap", () => {
    const lookups = createSessionReferenceLookups();
    for (let number = 1; number <= 60; number += 1) {
      expect(lookUp(lookups, `old ${number}`, `https://x/${number}`, 0, FOUND)).toBe("sent");
    }
    expect(lookUp(lookups, "old 61", "https://x/61", 0, FOUND)).toBe("over the cap");
    // Another account's key for the same PR is a new read, and the old answer isn't its own.
    expect(lookups.record.remembered("new 1")).toBeUndefined();
    expect(lookUp(lookups, "new 1", "https://x/1", 0, FOUND)).toBe("sent");
    expect(lookUp(lookups, "new 61", "https://x/61", 0, FOUND)).toBe("over the cap");
  });

  it("sends at most 120 lookups as one account: 60 PRs, and one retry of each failure", () => {
    const lookups = createSessionReferenceLookups();
    let sent = 0;
    // Every lookup fails, and the view keeps asking, long past every retry's wait.
    for (let now = 0; now <= 10 * FAILED_RETRY_MS; now += FAILED_RETRY_MS) {
      for (let number = 1; number <= 100; number += 1) {
        const failed: ReferenceLookup = { kind: "failed", readAt: now };
        if (lookUp(lookups, `key ${number}`, `https://x/${number}`, now, failed) === "sent") {
          sent += 1;
        }
      }
    }
    expect(MAX_ATTEMPTS_PER_REFERENCE).toBe(2);
    expect(sent).toBe(120);
  });
});

describe("followSharedReferenceAnswers", () => {
  it("tells the record of newer answers for the PRs it read, and of nothing else", () => {
    const queryClient = new QueryClient();
    const { record } = createSessionReferenceLookups();
    const read = ["pull-request-reference", "https://x/1", "github.com", "mac-octo"];
    const other = ["pull-request-reference", "https://x/2", "github.com", "mac-octo"];
    record.sent(JSON.stringify(read));
    record.answered(JSON.stringify(read), FOUND);
    const stop = followSharedReferenceAnswers(queryClient, record);
    const newer: ReferenceLookup = { ...FOUND, readAt: FOUND.readAt + 1 };
    queryClient.setQueryData(read, newer);
    queryClient.setQueryData(other, newer);
    // An older answer, or a failure, written later still loses to what the record has.
    queryClient.setQueryData(read, FOUND);
    queryClient.setQueryData(read, { kind: "failed", readAt: FOUND.readAt + 5 });
    expect(record.remembered(JSON.stringify(read))).toEqual(newer);
    expect(record.tracks(JSON.stringify(other))).toBe(false);
    stop();
    const newest: ReferenceLookup = { ...FOUND, readAt: FOUND.readAt + 9 };
    queryClient.setQueryData(read, newest);
    expect(record.remembered(JSON.stringify(read))).toEqual(newer);
  });
});

describe("sessionPullRequestSeeds", () => {
  /** A minute after the linked PR's fetch. */
  const NOW = 1_760_000;
  const LINKED = "https://github.com/acme/app/pull/12";
  const association = (fields: Record<string, unknown> = {}) => ({
    url: LINKED,
    host: "github.com",
    repository: "acme/app",
    number: 12,
    title: "Teach the parser",
    relationship: "attached" as const,
    state: "OPEN",
    is_draft: true,
    state_checked_at: 1_700,
    ...fields,
  });

  it("describes a linked PR as the host last fetched it, at that fetch's time", () => {
    expect(
      sessionPullRequestSeeds({ linked: [association()], selected: null, selectedReadAt: 0 }, NOW),
    ).toEqual([
      {
        url: LINKED,
        found: {
          kind: "found",
          pr: {
            url: LINKED,
            number: 12,
            title: "Teach the parser",
            state: "OPEN",
            is_draft: true,
            repository: "acme/app",
            updated_at: null,
          },
          readAt: 1_700_000,
        },
      },
    ]);
  });

  it.each([
    ["no title", { title: null }],
    ["no state", { state: null }],
    ["no fetch", { state_checked_at: null }],
  ])("skips a linked PR with %s", (_name, fields) => {
    expect(
      sessionPullRequestSeeds(
        { linked: [association(fields)], selected: null, selectedReadAt: 0 },
        NOW,
      ),
    ).toEqual([]);
  });

  it("describes the selected PR as of when its read went out", () => {
    const selected = {
      url: "https://github.com/acme/app/pull/40",
      number: 40,
      title: "Split words",
      state: "MERGED",
      is_draft: false,
    } satisfies KnownSessionPullRequests["selected"];
    expect(
      sessionPullRequestSeeds({ linked: [], selected, selectedReadAt: 1_750_000 }, NOW),
    ).toMatchObject([
      {
        url: "https://github.com/acme/app/pull/40",
        found: { pr: { state: "MERGED" }, readAt: 1_750_000 },
      },
    ]);
    // An overview with no send time says nothing a later read couldn't be mistaken for.
    expect(sessionPullRequestSeeds({ linked: [], selected, selectedReadAt: 0 }, NOW)).toEqual([]);
  });

  it("leaves a PR read longer ago than a found answer stays fresh to its link's lookup", () => {
    const selected = {
      url: "https://github.com/acme/app/pull/40",
      number: 40,
      title: "Split words",
      state: "OPEN",
      is_draft: false,
    } satisfies KnownSessionPullRequests["selected"];
    const known = { linked: [association()], selected, selectedReadAt: 1_700_000 };
    expect(sessionPullRequestSeeds(known, 1_700_000 + FOUND_FRESH_MS)).toHaveLength(2);
    expect(sessionPullRequestSeeds(known, 1_700_000 + FOUND_FRESH_MS + 1)).toEqual([]);
  });
});

describe("seedSessionReferences", () => {
  it("answers a seeded PR from the record, so no lookup goes out, and keeps a newer read", () => {
    const queryClient = new QueryClient();
    const lookups = createSessionReferenceLookups();
    const key = referenceQueryKey("u", "s1");
    const newer = { ...FOUND, readAt: 5_000 } satisfies ReferenceLookup;
    queryClient.setQueryData(key, newer);
    seedSessionReferences(queryClient, lookups.record, "s1", [
      { url: "u", found: FOUND as Extract<ReferenceLookup, { kind: "found" }> },
    ]);
    expect(lookups.record.insteadOfLookup(JSON.stringify(key), 0)).toEqual(newer);
    expect(queryClient.getQueryData(key)).toEqual(newer);
    // With nothing cached, the seed answers both.
    const other = referenceQueryKey("v", "s1");
    seedSessionReferences(queryClient, lookups.record, "s1", [
      { url: "v", found: FOUND as Extract<ReferenceLookup, { kind: "found" }> },
    ]);
    expect(lookups.record.insteadOfLookup(JSON.stringify(other), 0)).toEqual(FOUND);
    expect(queryClient.getQueryData(other)).toEqual(FOUND);
  });

  const seed = (readAt: number, state = "OPEN"): SessionPullRequestSeed => ({
    url: "u",
    found: {
      kind: "found",
      pr: {
        url: "u",
        number: 1,
        title: "t",
        state,
        is_draft: false,
        repository: "acme/app",
        updated_at: null,
      },
      readAt,
    },
  });

  it.each([
    ["an older read", { ...FOUND, readAt: 500 } satisfies ReferenceLookup],
    ["a failure", { kind: "failed", readAt: 9_000 } satisfies ReferenceLookup],
  ])("replaces %s in the cache and the record", (_name, cached) => {
    const queryClient = new QueryClient();
    const lookups = createSessionReferenceLookups();
    const key = referenceQueryKey("u", "s1");
    queryClient.setQueryData(key, cached);
    seedSessionReferences(queryClient, lookups.record, "s1", [seed(2_000, "MERGED")]);
    expect(queryClient.getQueryData(key)).toEqual(seed(2_000, "MERGED").found);
    expect(lookups.record.insteadOfLookup(JSON.stringify(key), 0)).toEqual(
      seed(2_000, "MERGED").found,
    );
  });

  it("keeps the newer of two seeds for one PR, in either order", () => {
    for (const seeds of [
      [seed(1_000), seed(2_000, "MERGED")],
      [seed(2_000, "MERGED"), seed(1_000)],
    ]) {
      const queryClient = new QueryClient();
      const lookups = createSessionReferenceLookups();
      const key = referenceQueryKey("u", "s1");
      seedSessionReferences(queryClient, lookups.record, "s1", seeds);
      expect(queryClient.getQueryData(key)).toMatchObject({ readAt: 2_000 });
      expect(lookups.record.insteadOfLookup(JSON.stringify(key), 0)).toMatchObject({
        readAt: 2_000,
      });
    }
  });
});
