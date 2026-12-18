import { describe, expect, it } from "vitest";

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
      "requiredChecks",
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
      requiredChecks: { names: ["build"], known: true },
    });
  });

  it("drops a value the catalog couldn't keep, so a load never refuses the entry", () => {
    const { data, fields } = metadataFields({
      title: "x".repeat(600),
      author: "not a login",
      head_sha: "short",
      required_checks: ["bad\nname"],
      required_checks_known: true,
    });

    expect(fields).toEqual(["title", "author", "refs", "requiredChecks"]);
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

  it("record a revalidation's checks with their ETags, and a truncated reviews page without one", () => {
    const client = new PullRequestMetadataClient({ namespace: null, enabled: () => true });
    const stamp = { readAt: 10, hostId: "host-1", bootId: "boot-1" };

    recordRevalidateRow(
      client,
      "conv_1",
      "github.com",
      stamp,
      {
        url: URL,
        status: "found",
        login: "active-user",
        reviews: {
          read_at: 10,
          etag: 'W/"r"',
          reviews: [{ login: "reviewer-user", state: "APPROVED" }],
          truncated: true,
        },
        checks: {
          read_at: 11,
          head_sha: HEAD,
          etags: { check_runs: ['W/"c1"'], status: 'W/"s"' },
          ci: { state: "passing", source: "rest", head_sha: HEAD },
        },
      },
      {},
      false,
    );

    const entry = client.lookup("conv_1", "github.com", URL);
    expect(entry?.data.ci).toEqual({ rollup: "passing", headSha: HEAD, source: "rest" });
    expect(entry?.validators.checks).toEqual({
      group: "checks",
      headSha: HEAD,
      runs: ['W/"c1"'],
      status: 'W/"s"',
      readAt: 11,
    });
    expect(entry?.data.reviews).toEqual([{ login: "reviewer-user", state: "APPROVED" }]);
    expect(entry?.validators.reviews).toBeUndefined();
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

describe("CI's source", () => {
  const stamp = { readAt: 10, hostId: "host-1", bootId: "boot-1" };

  function coldFill(readAt: number, ci: string): Record<string, unknown> {
    return {
      url: URL,
      status: "found",
      login: "active-user",
      read_at: readAt,
      fields: { ci, ci_head_sha: HEAD, title: `Read at ${readAt}` },
    };
  }

  function rest(client: PullRequestMetadataClient, readAt: number, state: string): void {
    recordRevalidateRow(
      client,
      "conv_1",
      "github.com",
      { ...stamp, readAt },
      {
        url: URL,
        status: "found",
        login: "active-user",
        checks: {
          read_at: readAt,
          head_sha: HEAD,
          etags: { check_runs: [], status: null },
          ci: { state, source: "rest", head_sha: HEAD },
        },
      },
      {},
      false,
    );
  }

  it("lets a cold fill's GraphQL CI fill a gap but never replace what REST decided for the head", () => {
    const client = new PullRequestMetadataClient({ namespace: null, enabled: () => true });

    recordColdFillRow(client, "conv_1", "github.com", stamp, coldFill(10, "pending"), false);
    expect(client.lookup("conv_1", "github.com", URL)?.data.ci).toEqual({
      rollup: "pending",
      headSha: HEAD,
      source: "graphql",
    });

    rest(client, 20, "failing");
    recordColdFillRow(client, "conv_1", "github.com", stamp, coldFill(30, "passing"), false);

    const entry = client.lookup("conv_1", "github.com", URL);
    expect(entry?.data.ci).toEqual({ rollup: "failing", headSha: HEAD, source: "rest" });
    // The rest of the cold fill's answer still lands.
    expect(entry?.data.title).toBe("Read at 30");
    client.close();
  });
});
