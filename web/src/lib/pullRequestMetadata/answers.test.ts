import { describe, expect, it } from "vitest";

import type { PullRequestAssociation } from "@/newPullRequestPage/hooks/usePullRequests";
import { catalogListRow } from "@/shell/pullRequestListCatalog";

import {
  answerRows,
  answerStamp,
  metadataFields,
  recordColdFillRow,
  recordRevalidateRow,
} from "./answers";
import { PullRequestMetadataClient } from "./client";

const HEAD = "a".repeat(40);
const URL = "https://github.com/example-org/example-repo/pull/7";

describe("metadataFields", () => {
  it("maps a host row to the catalog's fields and covers only what the row names", () => {
    const { data, fields } = metadataFields({
      title: "Make it faster",
      state: "open",
      is_draft: true,
      author: "author-user",
      requested_reviewers: ["reviewer-user"],
      requested_teams: ["example-org/core"],
      labels: [{ name: "bug", color: "D73A4A" }],
      updated_at: "2026-01-01T00:00:00Z",
      head_sha: HEAD,
      base_ref: "main",
      // An older host's required checks: nothing reads them now.
      required_checks: ["build"],
      required_checks_known: true,
    });

    expect(fields).toEqual([
      "title",
      "state",
      "author",
      "reviewers",
      "labels",
      "updatedAt",
      "refs",
    ]);
    expect(data).toEqual({
      title: "Make it faster",
      state: "OPEN",
      isDraft: true,
      author: "author-user",
      requestedReviewers: [
        { login: "reviewer-user", kind: "user" },
        { login: "example-org/core", kind: "team" },
      ],
      labels: [{ name: "bug", color: "d73a4a" }],
      updatedAt: Date.parse("2026-01-01T00:00:00Z"),
      headSha: HEAD,
      baseRef: "main",
    });
  });

  it("drops a value the catalog couldn't keep, so a load never refuses the entry", () => {
    const { data, fields } = metadataFields({
      title: "x".repeat(600),
      author: "not a login",
      head_sha: "short",
    });

    expect(fields).toEqual(["title", "author", "refs"]);
    expect(data).toEqual({});
  });
});

describe("answers", () => {
  it("are recognized only with the host's per-row stamp and the mode asked for", () => {
    const answer = {
      mode: "cold_fill",
      data: [{ url: URL }],
      pull_request_metadata: { read_at: 10, host_id: "host-1", boot_id: "boot-1", per_row: true },
    };

    expect(answerStamp(answer)).toEqual({ readAt: 10, hostId: "host-1", bootId: "boot-1" });
    expect(answerRows(answer, "cold_fill")).toEqual([{ url: URL }]);
    expect(answerRows(answer, "revalidate")).toBeNull();
    // A host that only stamps a batch, with no per-row logins, isn't a cold fill.
    expect(
      answerStamp({
        ...answer,
        pull_request_metadata: { read_at: 10, host_id: "h", boot_id: "b", login: "x" },
      }),
    ).toBeNull();
  });

  it("record a revalidation's GraphQL CI, and owe one the host held back", () => {
    const client = new PullRequestMetadataClient({ namespace: null, enabled: () => true });
    const stamp = { readAt: 10, hostId: "host-1", bootId: "boot-1" };
    const answered = (ci: Record<string, unknown>) =>
      recordRevalidateRow(
        client,
        "conv_1",
        "github.com",
        stamp,
        {
          url: URL,
          status: "found",
          login: "active-user",
          pull: { read_at: 10, etag: 'W/"p"', fields: { head_sha: HEAD, title: "Read" } },
          ci: { head_sha: HEAD, reason: "head_changed", ...ci },
        },
        {},
        false,
      );

    expect(answered({ read_at: 11, state: "passing" })).toEqual({
      outcome: "recorded",
      ciOwed: false,
      ciAnswered: true,
    });
    const entry = client.lookup("conv_1", "github.com", URL);
    expect(entry?.data.ci).toEqual({ rollup: "passing", headSha: HEAD, source: "graphql" });

    // Held back or failed: nothing is recorded, nothing reads as unchanged, and it's still owed.
    expect(answered({ deferred: true })).toEqual({
      outcome: "recorded",
      ciOwed: true,
      ciAnswered: true,
    });
    expect(answered({ failed: true })).toEqual({
      outcome: "recorded",
      ciOwed: true,
      ciAnswered: true,
    });
    expect(client.lookup("conv_1", "github.com", URL)?.setAt.ci?.readAt).toBe(11);
    client.close();
  });
});

describe("requested reviewers", () => {
  it("keep every valid team when one team name is bad", () => {
    const { data } = metadataFields({
      requested_reviewers: ["reviewer-user"],
      requested_teams: ["example-org/core", "not a team", "example-org/docs"],
    });

    expect(data.requestedReviewers).toEqual([
      { login: "reviewer-user", kind: "user" },
      { login: "example-org/core", kind: "team" },
      { login: "example-org/docs", kind: "team" },
    ]);
  });
});

describe("a cold fill's review decision", () => {
  const stamp = { readAt: 10, hostId: "host-1", bootId: "boot-1" };
  const association: PullRequestAssociation = {
    url: URL,
    host: "github.com",
    repository: "example-org/example-repo",
    number: 7,
    relationship: "created",
  };
  const coldFill = (
    client: PullRequestMetadataClient,
    extra: Record<string, unknown>,
    readAt = 10,
  ) =>
    recordColdFillRow(
      client,
      "conv_1",
      "github.com",
      stamp,
      {
        url: URL,
        status: "found",
        login: "active-user",
        read_at: readAt,
        fields: {
          state: "OPEN",
          is_draft: false,
          head_sha: HEAD,
          requested_reviewers: [],
          requested_teams: [],
          reviews: [{ login: "approver-user", state: "APPROVED" }],
          ...extra,
        },
      },
      false,
    );
  const review = (client: PullRequestMetadataClient) =>
    catalogListRow(association, client.lookup("conv_1", "github.com", URL)!).review;

  it("keeps one approval from reading as approved while GitHub requires more", () => {
    const client = new PullRequestMetadataClient({ namespace: null, enabled: () => true });

    coldFill(client, { review_decision: "REVIEW_REQUIRED" });

    expect(review(client)).toBe("review_required");
    client.close();
  });

  it("shows approved where GitHub's decision says so", () => {
    const client = new PullRequestMetadataClient({ namespace: null, enabled: () => true });

    coldFill(client, { review_decision: "APPROVED" });

    expect(review(client)).toBe("approved");
    expect(client.lookup("conv_1", "github.com", URL)?.reviewDecision).toEqual({
      decision: "APPROVED",
      headSha: HEAD,
    });
    client.close();
  });

  it("isn't trusted once a revalidation moves the head, nor set or cleared by one", () => {
    const client = new PullRequestMetadataClient({ namespace: null, enabled: () => true });
    coldFill(client, { review_decision: "REVIEW_REQUIRED" });

    recordRevalidateRow(
      client,
      "conv_1",
      "github.com",
      { ...stamp, readAt: 20 },
      {
        url: URL,
        status: "found",
        login: "active-user",
        pull: { read_at: 20, etag: 'W/"p"', fields: { head_sha: "b".repeat(40) } },
      },
      {},
      false,
    );

    const entry = client.lookup("conv_1", "github.com", URL);
    expect(entry?.reviewDecision).toEqual({ decision: "REVIEW_REQUIRED", headSha: HEAD });
    // The review-count rule, as for a row with no decision.
    expect(review(client)).toBe("approved");
    client.close();
  });

  it("from an older host, which reads none, leaves the row as it was", () => {
    const client = new PullRequestMetadataClient({ namespace: null, enabled: () => true });

    coldFill(client, {});
    expect(client.lookup("conv_1", "github.com", URL)?.reviewDecision).toBeUndefined();
    expect(review(client)).toBe("approved");

    // A host rolled back: its newer reviews leave no decision to qualify them.
    coldFill(client, { review_decision: "REVIEW_REQUIRED" }, 20);
    coldFill(client, {}, 30);
    expect(client.lookup("conv_1", "github.com", URL)?.reviewDecision).toBeUndefined();
    expect(review(client)).toBe("approved");
    client.close();
  });
});
