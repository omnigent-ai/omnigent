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
  const NOW = 1_760_000;
  const URL = "https://github.com/acme/app/pull/40";
  const selected = {
    url: URL,
    number: 40,
    title: "Split words",
    state: "MERGED",
    is_draft: false,
  } satisfies KnownSessionPullRequests["selected"];

  it("describes the selected PR as of when its read went out", () => {
    expect(
      sessionPullRequestSeeds({ linked: [], selected, selectedReadAt: 1_750_000 }, NOW),
    ).toEqual([
      {
        url: URL,
        found: {
          kind: "found",
          pr: {
            url: URL,
            number: 40,
            title: "Split words",
            state: "MERGED",
            is_draft: false,
            repository: "acme/app",
            updated_at: null,
          },
          readAt: 1_750_000,
        },
      },
    ]);
    // An overview with no send time says nothing a later read couldn't be mistaken for.
    expect(sessionPullRequestSeeds({ linked: [], selected, selectedReadAt: 0 }, NOW)).toEqual([]);
  });

  it("leaves a PR read longer ago than a found answer stays fresh to its link's lookup", () => {
    const known = { linked: [], selected, selectedReadAt: 1_700_000 };
    expect(sessionPullRequestSeeds(known, 1_700_000 + FOUND_FRESH_MS)).toHaveLength(1);
    expect(sessionPullRequestSeeds(known, 1_700_000 + FOUND_FRESH_MS + 1)).toEqual([]);
  });

  it.each([
    ["ahead of", 60_000],
    ["behind", -60_000],
  ])(
    "describes no linked PR by the server's check time, with its clock %s the browser's",
    (_name, skew) => {
      // The server checked it just now by its own clock, which the browser's can't be compared with.
      const linked = {
        url: "https://github.com/acme/app/pull/12",
        number: 12,
        title: "Teach the parser",
        state: "OPEN",
        is_draft: false,
        state_checked_at: (NOW + skew) / 1000,
      };
      expect(
        sessionPullRequestSeeds({ linked: [linked], selected: null, selectedReadAt: 0 }, NOW),
      ).toEqual([]);
    },
  );
});

describe("seedSessionReferences", () => {
  it("answers a link that spells the seeded PR's URL in another case, so no lookup goes out", () => {
    const queryClient = new QueryClient();
    const lookups = createSessionReferenceLookups(1);
    const selected = {
      url: "https://github.com/Example/Repo/pull/12",
      number: 12,
      title: "Split words",
      state: "MERGED",
      is_draft: false,
    };
    const seeds = sessionPullRequestSeeds({ linked: [], selected, selectedReadAt: 1_000 }, 2_000);
    seedSessionReferences(queryClient, lookups.record, "s1", seeds);
    const linkUrl = "https://github.com/example/repo/pull/12";
    const key = referenceQueryKey(linkUrl, "s1");
    expect(lookUp(lookups, JSON.stringify(key), linkUrl, 2_000, FOUND)).toBe(
      "answered by the record",
    );
    expect(queryClient.getQueryData(key)).toMatchObject({ pr: { state: "MERGED" } });
    // Both spellings take the one place the cap has for that PR.
    expect(lookups.budget.admit("other", "https://github.com/Example/Repo/pull/12")).toBe(true);
  });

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

  it("keeps the record's newer answer over an older seed once the cache has let it go", () => {
    const queryClient = new QueryClient();
    const lookups = createSessionReferenceLookups();
    const key = referenceQueryKey("u", "s1");
    lookups.record.answered(JSON.stringify(key), seed(3_000, "MERGED").found);
    seedSessionReferences(queryClient, lookups.record, "s1", [seed(1_000)]);
    expect(queryClient.getQueryData(key)).toEqual(seed(3_000, "MERGED").found);
    expect(lookups.record.remembered(JSON.stringify(key))).toEqual(seed(3_000, "MERGED").found);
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
